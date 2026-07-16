"""
Iter-27 tests:
- /api/portal/team GET/POST/PATCH/DELETE (Vendor Admin + Distributor)
- Bulk upload endpoints /api/{sales/customers, sales/dealers, org/customers, org/vendors} + templates
- Permission negative tests (SALES_EXECUTIVE 403 on portal/team; VENDOR staff blocked on ORG bulk)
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
def vendor_tok():
    return _login("demo-vendor@ceranexus.com")


@pytest.fixture(scope="module")
def dist_tok():
    return _login("distributor@stonewave.example")


@pytest.fixture(scope="module")
def sales_mgr_tok():
    return _login("sales-manager@stonewave.example")


@pytest.fixture(scope="module")
def org_admin_tok():
    return _login("org-admin@stonewave.example")


@pytest.fixture(scope="module")
def proc_tok():
    return _login("procurement@stonewave.example")


@pytest.fixture(scope="module")
def sales_exec_tok():
    return _login("sales-exec1@stonewave.example")


# ---------------- Portal team ----------------
class TestPortalTeamVendor:
    created_id = None

    def test_get_team(self, vendor_tok):
        r = requests.get(f"{BASE_URL}/api/portal/team", headers=_hdr(vendor_tok), timeout=30)
        assert r.status_code == 200
        data = r.json()
        assert "members" in data and "plan" in data
        assert isinstance(data["members"], list)
        # password_hash must be sanitized out
        for m in data["members"]:
            assert "password_hash" not in m

    def test_create_team_member(self, vendor_tok):
        email = f"TEST_vendor_{uuid.uuid4().hex[:8]}@ceranexus.test"
        payload = {
            "email": email,
            "full_name": "TEST Vendor Member",
            "role": "SALES_EXECUTIVE",
            "phone": "+91-9000000001",
            "price_access": False,
        }
        r = requests.post(f"{BASE_URL}/api/portal/team", headers=_hdr(vendor_tok),
                          json=payload, timeout=30)
        # accept 200 or 402 (seat limit reached — no capacity in demo plan)
        if r.status_code == 402:
            pytest.skip(f"vendor plan seat full: {r.text}")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["email"] == email
        assert d["role"] == "SALES_EXECUTIVE"
        assert "password_hash" not in d
        TestPortalTeamVendor.created_id = d["id"]

        # Verify via GET
        g = requests.get(f"{BASE_URL}/api/portal/team", headers=_hdr(vendor_tok), timeout=30)
        assert any(m["id"] == d["id"] for m in g.json()["members"])

    def test_update_team_member(self, vendor_tok):
        if not TestPortalTeamVendor.created_id:
            pytest.skip("no created member")
        uid = TestPortalTeamVendor.created_id
        r = requests.patch(f"{BASE_URL}/api/portal/team/{uid}", headers=_hdr(vendor_tok),
                           json={"full_name": "TEST Renamed"}, timeout=30)
        assert r.status_code == 200
        assert r.json()["full_name"] == "TEST Renamed"

    def test_cannot_delete_self(self, vendor_tok):
        me = requests.get(f"{BASE_URL}/api/auth/me", headers=_hdr(vendor_tok), timeout=30).json()
        my_id = me["user"]["id"]
        r = requests.delete(f"{BASE_URL}/api/portal/team/{my_id}", headers=_hdr(vendor_tok), timeout=30)
        assert r.status_code == 400

    def test_delete_team_member(self, vendor_tok):
        if not TestPortalTeamVendor.created_id:
            pytest.skip("no created member")
        uid = TestPortalTeamVendor.created_id
        r = requests.delete(f"{BASE_URL}/api/portal/team/{uid}", headers=_hdr(vendor_tok), timeout=30)
        assert r.status_code == 200
        assert r.json().get("ok")


class TestPortalTeamDistributor:
    def test_get_team_distributor(self, dist_tok):
        r = requests.get(f"{BASE_URL}/api/portal/team", headers=_hdr(dist_tok), timeout=30)
        assert r.status_code == 200
        assert "members" in r.json() and "plan" in r.json()


class TestPortalTeamPermissions:
    def test_sales_exec_forbidden_post(self, sales_exec_tok):
        r = requests.post(f"{BASE_URL}/api/portal/team", headers=_hdr(sales_exec_tok),
                          json={"email": "TEST_x@x.test", "full_name": "x", "role": "SALES_EXECUTIVE"},
                          timeout=30)
        assert r.status_code == 403


# ---------------- Bulk uploads ----------------
class TestSalesCustomerBulk:
    def test_template(self, sales_mgr_tok):
        r = requests.get(f"{BASE_URL}/api/sales/customers/template", headers=_hdr(sales_mgr_tok), timeout=30)
        assert r.status_code == 200
        assert "name" in r.text and "email" in r.text

    def test_bulk_create(self, sales_mgr_tok):
        rows = [
            {"name": f"TEST Cust {uuid.uuid4().hex[:6]}", "email": f"TEST_c1_{uuid.uuid4().hex[:6]}@t.test", "phone": "9"},
            {"name": f"TEST Cust {uuid.uuid4().hex[:6]}", "email": f"TEST_c2_{uuid.uuid4().hex[:6]}@t.test", "phone": "9"},
            {"name": "", "email": "bad@x.com"},  # error row
        ]
        r = requests.post(f"{BASE_URL}/api/sales/customers/bulk", headers=_hdr(sales_mgr_tok),
                          json={"customers": rows}, timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["created"] == 2
        assert d["total"] == 3
        assert len(d["errors"]) == 1


class TestSalesDealerBulk:
    def test_template(self, sales_mgr_tok):
        r = requests.get(f"{BASE_URL}/api/sales/dealers/template", headers=_hdr(sales_mgr_tok), timeout=30)
        assert r.status_code == 200
        assert "region" in r.text

    def test_bulk_create(self, sales_mgr_tok):
        rows = [
            {"name": f"TEST Deal {uuid.uuid4().hex[:6]}", "email": f"TEST_d_{uuid.uuid4().hex[:6]}@t.test", "region": "Gujarat"},
        ]
        r = requests.post(f"{BASE_URL}/api/sales/dealers/bulk", headers=_hdr(sales_mgr_tok),
                          json={"dealers": rows}, timeout=30)
        assert r.status_code == 200
        assert r.json()["created"] == 1


class TestOrgCustomerBulk:
    def test_template(self, org_admin_tok):
        r = requests.get(f"{BASE_URL}/api/org/customers/template", headers=_hdr(org_admin_tok), timeout=30)
        assert r.status_code == 200
        assert "gstin" in r.text

    def test_bulk_create(self, org_admin_tok):
        rows = [
            {"name": f"TEST OrgCust {uuid.uuid4().hex[:6]}", "contact_email": f"TEST_oc_{uuid.uuid4().hex[:6]}@t.test",
             "gstin": "29ABCDE1234F1Z5", "credit_limit": "50000"},
        ]
        r = requests.post(f"{BASE_URL}/api/org/customers/bulk", headers=_hdr(org_admin_tok),
                          json={"customers": rows}, timeout=30)
        assert r.status_code == 200
        assert r.json()["created"] == 1


class TestOrgVendorBulk:
    def test_template(self, proc_tok):
        r = requests.get(f"{BASE_URL}/api/org/vendors/template", headers=_hdr(proc_tok), timeout=30)
        assert r.status_code == 200
        assert "gst_number" in r.text or "gstin" in r.text

    def test_bulk_create(self, proc_tok):
        rows = [
            {"name": f"TEST OrgVend {uuid.uuid4().hex[:6]}", "contact_person": "Amit", "email": f"TEST_v_{uuid.uuid4().hex[:6]}@t.test"},
        ]
        r = requests.post(f"{BASE_URL}/api/org/vendors/bulk", headers=_hdr(proc_tok),
                          json={"vendors": rows}, timeout=30)
        assert r.status_code == 200
        assert r.json()["created"] == 1


class TestBulkPermissions:
    def test_sales_exec_org_customer_bulk_403(self, sales_exec_tok):
        # sales exec is not in allowed org-customer bulk list
        r = requests.post(f"{BASE_URL}/api/org/customers/bulk", headers=_hdr(sales_exec_tok),
                          json={"customers": [{"name": "TEST_x"}]}, timeout=30)
        assert r.status_code == 403

    def test_vendor_admin_org_customer_bulk_403(self, vendor_tok):
        # vendor is different tenant — should also be 403 (role not allowed)
        r = requests.post(f"{BASE_URL}/api/org/customers/bulk", headers=_hdr(vendor_tok),
                          json={"customers": [{"name": "TEST_x"}]}, timeout=30)
        assert r.status_code == 403
