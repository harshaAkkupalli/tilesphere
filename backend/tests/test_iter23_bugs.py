"""
Iteration 23 regression tests — corrected schemas.
Covers:
- Bug 2: PDF redesign — no 'TileSphere' branding, ₹ Unicode renders, structural checks
- Bug 3a: Org Admin PR/PO auto-approve; sequential PR numbers
- Bug 3b: Executive/Manager submissions still route to PENDING_APPROVAL
- Regression: dispatch sequential numbers, CA audit note create, finished-products mirror
"""
import re
import subprocess
import time
import pytest
import requests

with open('/app/frontend/.env') as f:
    for line in f:
        if line.startswith('REACT_APP_BACKEND_URL='):
            BASE_URL = line.split('=', 1)[1].strip().rstrip('/')
            break

API = f"{BASE_URL}/api"

ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")
PROC_MGR = ("procurement@stonewave.example", "Demo@123")
CA_USER = ("ca@stonewave.example", "Demo@123")


def _login(email, password):
    r = requests.post(f"{API}/auth/login",
                      json={"email": email, "password": password}, timeout=30)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    return r.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


@pytest.fixture(scope="session")
def oa_token():
    return _login(*ORG_ADMIN)


@pytest.fixture(scope="session")
def pm_token():
    return _login(*PROC_MGR)


@pytest.fixture(scope="session")
def ca_token():
    return _login(*CA_USER)


# -------------------- Bug 3a: ORG_ADMIN auto-approve + sequential PR series --------------------
class TestOrgAdminAutoApprove:
    def test_pr_auto_approved_and_sequential(self, oa_token):
        prs = []
        for i in range(2):
            r = requests.post(f"{API}/procurement/requisitions",
                              headers=_h(oa_token),
                              json={
                                  "title": f"TEST_iter23_PR_{i}_{int(time.time())}",
                                  "lines": [{"item_name": "Item A", "quantity": 5, "unit": "pcs", "estimated_price": 100}]
                              }, timeout=30)
            assert r.status_code in (200, 201), f"PR create failed: {r.status_code} {r.text}"
            d = r.json()
            assert d.get("status") == "APPROVED", f"expected APPROVED, got {d.get('status')}: {d}"
            prs.append(d)
            time.sleep(0.2)

        num_re = re.compile(r"PR-(\d{4})-(\d+)")
        nums = []
        for pr in prs:
            m = num_re.match(pr.get("number", ""))
            assert m, f"PR number format unexpected: {pr.get('number')}"
            nums.append(int(m.group(2)))
        assert nums[1] == nums[0] + 1, f"PR numbers not sequential: {nums}"

    def test_po_auto_approved_org_admin(self, oa_token):
        vr = requests.get(f"{API}/org/vendors", headers=_h(oa_token), timeout=30)
        assert vr.status_code == 200, vr.text
        vendors = vr.json() if isinstance(vr.json(), list) else vr.json().get("items", [])
        assert vendors, "no org vendors available for PO test"
        vid = vendors[0].get("id") or vendors[0].get("_id")

        body = {
            "title": f"TEST_iter23_PO_{int(time.time())}",
            "vendor_id": vid,
            "lines": [{"item_name": "Widget", "quantity": 2, "unit": "pcs", "unit_price": 500, "hsn_code": "6907"}]
        }
        r = requests.post(f"{API}/procurement/purchase-orders",
                          headers=_h(oa_token), json=body, timeout=30)
        assert r.status_code in (200, 201), f"PO create failed: {r.status_code} {r.text}"
        po = r.json()
        po_id = po.get("id")

        # Regression: vendor_source ORG_MASTER for vendor_id-only path
        assert po.get("vendor_source") == "ORG_MASTER", f"unexpected vendor_source: {po.get('vendor_source')}: {po}"

        s = requests.post(f"{API}/procurement/purchase-orders/{po_id}/submit",
                          headers=_h(oa_token), timeout=30)
        assert s.status_code in (200, 201), f"PO submit failed: {s.status_code} {s.text}"
        submitted = s.json()
        # accept top-level status or approval_state.status
        status = submitted.get("status") or (submitted.get("approval_state") or {}).get("status")
        assert status == "APPROVED", f"expected APPROVED, got {status}: {submitted}"
        approval = submitted.get("approval_state") or {}
        # auto_reason may live under different keys — check any string in approval mentions org admin
        approval_blob = str(approval).lower()
        assert "org_admin" in approval_blob or "org admin" in approval_blob or approval.get("auto_approved_by") == "ORG_ADMIN", \
            f"approval_state should mention Org Admin: {approval}"


# -------------------- Bug 3b: PM submissions route to PENDING_APPROVAL --------------------
class TestProcurementManagerApprovalQueue:
    _pr_id = None

    def test_pm_pr_goes_pending(self, pm_token, oa_token):
        # Create PR
        r = requests.post(f"{API}/procurement/requisitions",
                          headers=_h(pm_token),
                          json={
                              "title": f"TEST_iter23_PR_PM_{int(time.time())}",
                              "lines": [{"item_name": "Item PM", "quantity": 3, "unit": "pcs", "estimated_price": 200}]
                          }, timeout=30)
        assert r.status_code in (200, 201), f"PM PR create failed: {r.status_code} {r.text}"
        pr = r.json()
        assert pr.get("status") == "DRAFT", f"PM PR should start DRAFT, got {pr.get('status')}"
        pr_id = pr.get("id")
        TestProcurementManagerApprovalQueue._pr_id = pr_id

        # Submit PR
        s = requests.post(f"{API}/procurement/requisitions/{pr_id}/submit",
                          headers=_h(pm_token), timeout=30)
        assert s.status_code in (200, 201), f"PM PR submit failed: {s.status_code} {s.text}"
        sd = s.json()
        assert sd.get("status") == "PENDING_APPROVAL", f"expected PENDING_APPROVAL, got {sd.get('status')}: {sd}"

        # notification to org-admin
        time.sleep(1)
        n = requests.get(f"{API}/notifications", headers=_h(oa_token), timeout=30)
        assert n.status_code == 200
        notifs = n.json() if isinstance(n.json(), list) else n.json().get("items", [])
        found = any((pr_id and pr_id in str(x)) or "approval" in str(x).lower() for x in notifs)
        assert found, f"no approval notification for org-admin (searched {len(notifs)} notifs)"

    def test_pm_po_goes_pending(self, pm_token):
        vr = requests.get(f"{API}/org/vendors", headers=_h(pm_token), timeout=30)
        vendors = vr.json() if isinstance(vr.json(), list) else vr.json().get("items", [])
        if not vendors:
            pytest.skip("no vendors visible to PM")
        vid = vendors[0].get("id") or vendors[0].get("_id")

        r = requests.post(f"{API}/procurement/purchase-orders",
                          headers=_h(pm_token),
                          json={
                              "title": f"TEST_iter23_PO_PM_{int(time.time())}",
                              "vendor_id": vid,
                              "lines": [{"item_name": "Widget", "quantity": 1, "unit": "pcs", "unit_price": 300, "hsn_code": "6907"}]
                          }, timeout=30)
        assert r.status_code in (200, 201), f"PM PO create failed: {r.status_code} {r.text}"
        po_id = r.json().get("id")

        s = requests.post(f"{API}/procurement/purchase-orders/{po_id}/submit",
                          headers=_h(pm_token), timeout=30)
        assert s.status_code in (200, 201), f"PM PO submit failed: {s.status_code} {s.text}"
        sd = s.json()
        status = sd.get("status") or (sd.get("approval_state") or {}).get("status")
        assert status == "PENDING_APPROVAL", f"expected PENDING_APPROVAL, got {status}: {sd}"


# -------------------- Bug 2: PDF redesign --------------------
class TestPdfRedesign:
    _dsp_id = None
    _token = None

    def test_create_dispatch_with_gst_tds(self, oa_token):
        body = {
            "customer_name": "TEST_iter23_Customer",
            "customer_email": "test-iter23@example.com",
            "vehicle_no": "MH-14-XY-9999",
            "gst_percent": 18.0,
            "tds_percent": 2.0,
            "freight": 1500,
            "lines": [
                {"product_name": "Vitrified 800x800", "product_code": "V800",
                 "size": "800x800", "hsn_code": "6907",
                 "quantity": 10, "unit": "box", "unit_price": 500},
                {"product_name": "Wall Tile 300x600", "product_code": "W300",
                 "size": "300x600", "hsn_code": "6907",
                 "quantity": 5, "unit": "box", "unit_price": 800},
            ],
        }
        r = requests.post(f"{API}/org/dispatches", headers=_h(oa_token), json=body, timeout=30)
        assert r.status_code in (200, 201), f"dispatch create failed: {r.status_code} {r.text}"
        d = r.json()
        assert d.get("customer_name") == "TEST_iter23_Customer", f"customer_name not propagated: {d}"
        TestPdfRedesign._dsp_id = d["id"]
        TestPdfRedesign._token = oa_token

    @pytest.mark.parametrize("kind", ["invoice", "eway", "challan"])
    def test_dispatch_pdfs(self, kind):
        assert TestPdfRedesign._dsp_id, "dispatch not created"
        r = requests.get(f"{API}/org/dispatches/{TestPdfRedesign._dsp_id}/pdf/{kind}",
                         headers=_h(TestPdfRedesign._token), timeout=60)
        assert r.status_code == 200, f"{kind} PDF status {r.status_code}: {r.text[:200]}"
        assert r.content[:4] == b"%PDF", f"{kind} PDF header invalid"
        assert len(r.content) > 10_000, f"{kind} PDF too small: {len(r.content)} bytes"

        path = f"/tmp/dsp_{kind}.pdf"
        with open(path, "wb") as f:
            f.write(r.content)

        text_out = subprocess.run(["pdftotext", "-enc", "UTF-8", "-layout", path, "-"],
                                  capture_output=True, timeout=30)
        text = text_out.stdout.decode("utf-8", errors="ignore")

        assert "TileSphere" not in text, f"'TileSphere' string found in {kind} PDF!"
        assert "\u20B9" in text, f"₹ (U+20B9) NOT found in {kind} PDF text (found chars: {[hex(ord(c)) for c in set(text) if ord(c)>127][:10]})"

        if kind == "invoice":
            assert re.search(r"tax\s*invoice", text, re.I), "no 'Tax Invoice' title in invoice PDF"
            assert re.search(r"hsn", text, re.I), "no HSN column"
            assert re.search(r"gst", text, re.I), "no GST line"
            assert re.search(r"tds", text, re.I), "no TDS line"
            assert re.search(r"(grand\s*total|amount\s*(in\s*)?words|total)", text, re.I), \
                "no Grand Total / amount-in-words band"
            assert "TEST_iter23_Customer" in text, "customer name not in invoice"

    def test_po_pdf(self, oa_token):
        # find any APPROVED PO
        r = requests.get(f"{API}/procurement/purchase-orders", headers=_h(oa_token), timeout=30)
        assert r.status_code == 200
        pos = r.json() if isinstance(r.json(), list) else r.json().get("items", [])
        po = next((p for p in pos if p.get("status") == "APPROVED"), None)
        if not po:
            pytest.skip("no APPROVED PO available for PO PDF test")

        po_id = po.get("id")
        pr = requests.get(f"{API}/procurement/purchase-orders/{po_id}/pdf",
                          headers=_h(oa_token), timeout=60)
        assert pr.status_code == 200, f"PO PDF status {pr.status_code}: {pr.text[:200]}"
        assert pr.content[:4] == b"%PDF"
        assert len(pr.content) > 3_000

        path = "/tmp/po_iter23.pdf"
        with open(path, "wb") as f:
            f.write(pr.content)
        text = subprocess.run(["pdftotext", "-enc", "UTF-8", "-layout", path, "-"],
                              capture_output=True, timeout=30).stdout.decode("utf-8", errors="ignore")
        assert "TileSphere" not in text, "'TileSphere' string found in PO PDF!"
        assert re.search(r"purchase\s*order", text, re.I), "no 'Purchase Order' title"
        assert re.search(r"hsn", text, re.I), "no HSN column in PO PDF"


# -------------------- Regression --------------------
class TestRegression:
    def test_sequential_dispatch_numbers(self, oa_token):
        nums = []
        for i in range(2):
            body = {
                "customer_name": f"TEST_iter23_seq_{i}",
                "lines": [{"product_name": "Item X", "product_code": f"IX{i}",
                           "quantity": 1, "unit": "pcs", "unit_price": 100}],
            }
            r = requests.post(f"{API}/org/dispatches", headers=_h(oa_token),
                              json=body, timeout=30)
            assert r.status_code in (200, 201), f"dispatch failed: {r.text}"
            d = r.json()
            inv = d.get("invoice_number") or d.get("number", "")
            m = re.search(r"(\d+)$", inv)
            assert m, f"unexpected dispatch number format: {inv}"
            nums.append(int(m.group(1)))
            time.sleep(0.2)
        assert nums[1] == nums[0] + 1, f"dispatch numbers not sequential: {nums}"

    def test_ca_can_create_audit_note(self, ca_token):
        body = {
            "title": f"TEST_iter23_CA_note_{int(time.time())}",
            "category": "GST",
            "severity": "OBSERVATION",
            "body": "iter-23 regression audit entry",
            "period": "FY 2025-26",
        }
        r = requests.post(f"{API}/org/audit-notes", headers=_h(ca_token),
                          json=body, timeout=30)
        assert r.status_code in (200, 201), f"CA note create failed: {r.status_code} {r.text}"
        assert r.json().get("title") == body["title"]

    def test_finished_products_mirror_items(self, oa_token):
        code = f"TEST-FP-{int(time.time())}"
        body = {
            "name": f"TEST_iter23_FP",
            "code": code,
            "size": "600x600",
            "design_name": "Marble",
            "hsn_code": "6907",
            "unit": "box",
            "sale_price": 999,
            "tax_percent": 18,
        }
        r = requests.post(f"{API}/org/finished-products",
                          headers=_h(oa_token), json=body, timeout=30)
        assert r.status_code in (200, 201), f"FP create failed: {r.status_code} {r.text}"
        fp = r.json()
        assert fp.get("code") == code

        # verify mirror in inventory/items
        ir = requests.get(f"{API}/inventory/items", headers=_h(oa_token), timeout=30)
        assert ir.status_code == 200
        items = ir.json() if isinstance(ir.json(), list) else ir.json().get("items", [])
        assert any(it.get("sku") == code for it in items), "FP not mirrored into inventory items"
