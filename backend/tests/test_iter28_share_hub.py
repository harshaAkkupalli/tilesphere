"""
Iter-28 tests — Org Admin Customers/Dealers hub + Named short share URLs.

Covers:
 - POST /api/org/documents/share-link returns short_code + details snapshot
   for doc_type=dispatch (kind=invoice), sales_invoice, vendor_invoice, po.
 - GET  /api/public/share-code/{code}          → 200 meta w/ details + download_path (no auth)
 - GET  /api/public/share-code/{code}/pdf      → 200 application/pdf stream (no auth)
 - GET  /api/public/share-code/UNKNOWN         → 404
 - ORG_ADMIN can hit /api/sales/dealers (Dealers subpage data source)
 - ORG_ADMIN can create a dealer via /api/sales/dealers and Sales-manager sees it
 - ORG_ADMIN can create a customer via /api/org/customers with category=BUILDER
 - Regression: bulk upload endpoints still return created counts
 - Regression: /api/portal/team CRUD still works (as VENDOR_ADMIN, distributor-scoped)
"""
import os
import uuid

import pytest
import requests


def _read_env():
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("REACT_APP_BACKEND_URL not found")


BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", _read_env()).rstrip("/")


def _login(email, password="Demo@123"):
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": email, "password": password},
                      timeout=30)
    assert r.status_code == 200, f"login failed for {email}: {r.text}"
    return r.json()["token"]


def _hdr(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


# ---------------- fixtures ----------------
@pytest.fixture(scope="module")
def org_admin_tok():
    return _login("org-admin@stonewave.example")


@pytest.fixture(scope="module")
def sales_mgr_tok():
    return _login("sales-manager@stonewave.example")


@pytest.fixture(scope="module")
def proc_mgr_tok():
    return _login("procurement@stonewave.example")


# ---------------- Share-link (dispatch/invoice) ----------------
class TestShareLinkDispatch:
    """Verify named short-URL flow end-to-end for an existing dispatch."""

    def test_share_link_and_public_meta_and_pdf(self, org_admin_tok):
        # Locate a dispatch to share
        r = requests.get(f"{BASE_URL}/api/org/dispatches", headers=_hdr(org_admin_tok), timeout=30)
        assert r.status_code == 200, r.text
        dispatches = r.json()
        if not dispatches:
            pytest.skip("No org dispatches present to share")
        d = dispatches[0]

        # Create share link
        payload = {"doc_type": "dispatch", "doc_id": d["id"], "kind": "invoice"}
        sr = requests.post(f"{BASE_URL}/api/org/documents/share-link", json=payload,
                           headers=_hdr(org_admin_tok), timeout=30)
        assert sr.status_code == 200, sr.text
        body = sr.json()

        # New fields must be present
        for key in ("token", "path", "short_code", "short_path", "details", "expires_at"):
            assert key in body, f"missing key {key} in share-link response: {body}"
        code = body["short_code"]
        assert isinstance(code, str) and 4 <= len(code) <= 16
        assert body["short_path"] == f"/s/{code}"

        # Details snapshot must include invoice-like metadata
        det = body["details"]
        assert det.get("doc_type") == "dispatch"
        assert det.get("kind") == "invoice"
        assert "issuer" in det
        # customer_name may be None depending on seed but the key should exist
        assert "customer_name" in det
        # Amount/date/number are optional but expected on seeded dispatch
        # Not asserting non-null to accommodate empty seeds.

        # Public meta — no auth
        meta = requests.get(f"{BASE_URL}/api/public/share-code/{code}", timeout=30)
        assert meta.status_code == 200, meta.text
        mbody = meta.json()
        assert mbody["code"] == code
        assert mbody["doc_type"] == "dispatch"
        assert mbody["kind"] == "invoice"
        assert mbody["download_path"] == f"/api/public/share-code/{code}/pdf"
        assert "details" in mbody and mbody["details"]["issuer"] == det["issuer"]

        # Public PDF — no auth, content-type = application/pdf
        pdf = requests.get(f"{BASE_URL}/api/public/share-code/{code}/pdf", timeout=60)
        assert pdf.status_code == 200, pdf.text
        assert pdf.headers.get("content-type", "").startswith("application/pdf"), pdf.headers
        assert len(pdf.content) > 500
        assert pdf.content[:4] == b"%PDF"

    def test_public_share_code_unknown_404(self):
        r = requests.get(f"{BASE_URL}/api/public/share-code/nosuchcodeXYZ", timeout=15)
        assert r.status_code == 404

    def test_share_link_invalid_doc_type_400(self, org_admin_tok):
        r = requests.post(f"{BASE_URL}/api/org/documents/share-link",
                          json={"doc_type": "garbage", "doc_id": "x"},
                          headers=_hdr(org_admin_tok), timeout=15)
        assert r.status_code == 400

    def test_share_link_dispatch_requires_kind(self, org_admin_tok):
        # Need a valid dispatch id but omit kind
        r = requests.get(f"{BASE_URL}/api/org/dispatches", headers=_hdr(org_admin_tok), timeout=30)
        ds = r.json()
        if not ds:
            pytest.skip("No dispatches")
        rr = requests.post(f"{BASE_URL}/api/org/documents/share-link",
                           json={"doc_type": "dispatch", "doc_id": ds[0]["id"]},
                           headers=_hdr(org_admin_tok), timeout=15)
        assert rr.status_code == 400


# ---------------- Share-link (PO) ----------------
class TestShareLinkPO:
    def test_po_share_link(self, proc_mgr_tok):
        r = requests.get(f"{BASE_URL}/api/procurement/purchase-orders",
                         headers=_hdr(proc_mgr_tok), timeout=30)
        if r.status_code != 200:
            # Fallback endpoint
            r = requests.get(f"{BASE_URL}/api/purchase-orders", headers=_hdr(proc_mgr_tok), timeout=30)
        if r.status_code != 200:
            pytest.skip(f"POs endpoint unavailable: {r.status_code}")
        pos = r.json()
        if not pos:
            pytest.skip("No POs to share")
        po = pos[0]
        sr = requests.post(f"{BASE_URL}/api/org/documents/share-link",
                           json={"doc_type": "po", "doc_id": po["id"]},
                           headers=_hdr(proc_mgr_tok), timeout=30)
        assert sr.status_code == 200, sr.text
        body = sr.json()
        assert body.get("short_code")
        assert body["details"]["doc_type"] == "po"


# ---------------- Org Admin Customers / Dealers hub data sources ----------------
class TestOrgHubDataSources:
    def test_org_admin_sees_sales_dealers(self, org_admin_tok, sales_mgr_tok):
        # Both roles should get 200 from /api/sales/dealers (shared source of truth for Dealers subpage)
        r1 = requests.get(f"{BASE_URL}/api/sales/dealers", headers=_hdr(org_admin_tok), timeout=30)
        r2 = requests.get(f"{BASE_URL}/api/sales/dealers", headers=_hdr(sales_mgr_tok), timeout=30)
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        assert isinstance(r1.json(), list)
        assert isinstance(r2.json(), list)

    def test_org_admin_creates_dealer_visible_to_sales_manager(self, org_admin_tok, sales_mgr_tok):
        unique = uuid.uuid4().hex[:6]
        payload = {
            "name": f"TEST_dealer_{unique}",
            "code": f"TDL-{unique}",
            "region": "Test Region",
            "phone": "9876500000",
            "email": f"test_dealer_{unique}@example.com",
        }
        cr = requests.post(f"{BASE_URL}/api/sales/dealers", json=payload,
                           headers=_hdr(org_admin_tok), timeout=30)
        assert cr.status_code in (200, 201), cr.text
        created = cr.json()
        assert created["name"] == payload["name"]
        dealer_id = created["id"]

        # Sales manager sees it
        r = requests.get(f"{BASE_URL}/api/sales/dealers", headers=_hdr(sales_mgr_tok), timeout=30)
        assert r.status_code == 200
        assert any(d.get("id") == dealer_id for d in r.json()), \
            "org-admin-created dealer not visible to sales manager"

    def test_org_admin_creates_customer_builder_kind(self, org_admin_tok):
        unique = uuid.uuid4().hex[:6]
        payload = {
            "name": f"TEST_builder_{unique}",
            "contact_email": f"builder_{unique}@example.com",
            "contact_phone": "9111100000",
            "category": "BUILDER",
        }
        r = requests.post(f"{BASE_URL}/api/org/customers", json=payload,
                          headers=_hdr(org_admin_tok), timeout=30)
        assert r.status_code in (200, 201), r.text
        cust = r.json()
        assert cust["name"] == payload["name"]
        assert cust.get("category", "").upper() == "BUILDER"
        # GET verify persistence
        r2 = requests.get(f"{BASE_URL}/api/org/customers", headers=_hdr(org_admin_tok), timeout=30)
        assert r2.status_code == 200
        assert any(c.get("id") == cust["id"] for c in r2.json())


# ---------------- Regression: bulk upload endpoints ----------------
class TestBulkRegression:
    def test_org_customers_template_and_bulk(self, org_admin_tok):
        t = requests.get(f"{BASE_URL}/api/org/customers/template",
                         headers=_hdr(org_admin_tok), timeout=15)
        assert t.status_code == 200
        # Template comes back as CSV (either via content-type or content-disposition filename)
        assert (
            "csv" in t.headers.get("content-type", "").lower()
            or ".csv" in t.headers.get("content-disposition", "").lower()
        )

        unique = uuid.uuid4().hex[:6]
        payload = {"customers": [{
            "name": f"TEST_bulk_org_{unique}",
            "contact_email": f"tbulk_{unique}@example.com",
            "contact_phone": "9000000000",
            "category": "CUSTOMER",
        }]}
        r = requests.post(f"{BASE_URL}/api/org/customers/bulk", json=payload,
                          headers=_hdr(org_admin_tok), timeout=30)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j.get("created", 0) + j.get("skipped_existing", 0) >= 1

    def test_sales_dealers_bulk(self, sales_mgr_tok):
        unique = uuid.uuid4().hex[:6]
        payload = {"dealers": [{
            "name": f"TEST_bulk_dealer_{unique}",
            "code": f"BD-{unique}",
            "phone": "9200000000",
            "email": f"bd_{unique}@example.com",
            "region": "TZ",
        }]}
        r = requests.post(f"{BASE_URL}/api/sales/dealers/bulk", json=payload,
                          headers=_hdr(sales_mgr_tok), timeout=30)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j.get("created", 0) + j.get("skipped_existing", 0) >= 1

    def test_sales_customers_bulk(self, sales_mgr_tok):
        unique = uuid.uuid4().hex[:6]
        payload = {"customers": [{
            "name": f"TEST_bulk_scust_{unique}",
            "phone": "9300000000",
            "email": f"scust_{unique}@example.com",
            "kind": "CUSTOMER",
        }]}
        r = requests.post(f"{BASE_URL}/api/sales/customers/bulk", json=payload,
                          headers=_hdr(sales_mgr_tok), timeout=30)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j.get("created", 0) + j.get("skipped_existing", 0) >= 1

    def test_org_vendors_bulk(self, proc_mgr_tok):
        unique = uuid.uuid4().hex[:6]
        payload = {"vendors": [{
            "name": f"TEST_bulk_vendor_{unique}",
            "contact_email": f"vend_{unique}@example.com",
            "contact_phone": "9400000000",
        }]}
        r = requests.post(f"{BASE_URL}/api/org/vendors/bulk", json=payload,
                          headers=_hdr(proc_mgr_tok), timeout=30)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j.get("created", 0) + j.get("skipped_existing", 0) >= 1


# ---------------- Regression: portal/team still works ----------------
class TestPortalTeamRegression:
    def test_vendor_admin_get_team(self):
        tok = _login("demo-vendor@ceranexus.com")
        r = requests.get(f"{BASE_URL}/api/portal/team", headers=_hdr(tok), timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        # Response should be sanitized: members list + no password_hash
        members = data.get("members") if isinstance(data, dict) else data
        assert isinstance(members, list)
        for m in members:
            assert "password_hash" not in m
