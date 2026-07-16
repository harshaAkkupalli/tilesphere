"""Iter-26 backend tests: Bulk upload + share-link + public share endpoints."""
import os
import time
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
assert BASE_URL, "REACT_APP_BACKEND_URL missing"

ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")
FINANCE = ("finance@stonewave.example", "Demo@123")
SUPER_ADMIN = ("admin@projexino.com", "Admin@123")


def _login(email, password):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password}, timeout=20)
    assert r.status_code == 200, f"login failed {email}: {r.status_code} {r.text}"
    data = r.json()
    tok = data.get("access_token") or data.get("token")
    assert tok, f"no token in login response: {data}"
    return tok


@pytest.fixture(scope="module")
def admin_token():
    return _login(*ORG_ADMIN)


@pytest.fixture(scope="module")
def finance_token():
    return _login(*FINANCE)


@pytest.fixture(scope="module")
def admin_hdr(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


@pytest.fixture(scope="module")
def finance_hdr(finance_token):
    return {"Authorization": f"Bearer {finance_token}"}


# ----------- Templates -----------

class TestTemplates:
    def test_items_template_csv(self, admin_hdr):
        r = requests.get(f"{BASE_URL}/api/inventory/items/template", headers=admin_hdr, timeout=20)
        assert r.status_code == 200
        assert "text/csv" in r.headers.get("content-type", "")
        assert "sku" in r.text and "name" in r.text and "item_type" in r.text

    def test_fp_template_csv(self, admin_hdr):
        r = requests.get(f"{BASE_URL}/api/org/finished-products/template", headers=admin_hdr, timeout=20)
        assert r.status_code == 200
        assert "text/csv" in r.headers.get("content-type", "")
        assert "code" in r.text and "name" in r.text and "size" in r.text


# ----------- Bulk upload items -----------

class TestBulkItems:
    def test_bulk_items_create_and_dedup(self, admin_hdr):
        unique = uuid.uuid4().hex[:8].upper()
        sku1 = f"TEST-{unique}-A"
        sku2 = f"TEST-{unique}-B"
        payload = {"items": [
            {"sku": sku1, "name": "Iter26 Item A", "item_type": "RAW", "unit": "kg",
             "reorder_level": 10, "standard_cost": 5, "sale_price": 0, "hsn_code": "2508"},
            {"sku": sku2, "name": "Iter26 Item B", "item_type": "PACKING", "unit": "unit",
             "reorder_level": 5, "standard_cost": 2, "sale_price": 0, "hsn_code": "4819"},
        ]}
        r = requests.post(f"{BASE_URL}/api/inventory/items/bulk", json=payload, headers=admin_hdr, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["created"] == 2
        assert data["skipped_existing"] == 0
        assert isinstance(data["errors"], list)

        # duplicate submission → skipped
        r2 = requests.post(f"{BASE_URL}/api/inventory/items/bulk", json=payload, headers=admin_hdr, timeout=30)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["skipped_existing"] == 2
        assert d2["created"] == 0

    def test_bulk_items_validation_errors(self, admin_hdr):
        payload = {"items": [{"sku": "", "name": ""}]}
        r = requests.post(f"{BASE_URL}/api/inventory/items/bulk", json=payload, headers=admin_hdr, timeout=20)
        assert r.status_code == 200
        d = r.json()
        assert d["created"] == 0
        assert len(d["errors"]) == 1


# ----------- Bulk upload finished products -----------

class TestBulkFinishedProducts:
    def test_bulk_fp_create_and_dedup(self, admin_hdr):
        unique = uuid.uuid4().hex[:8].upper()
        code1 = f"TFP-{unique}-1"
        code2 = f"TFP-{unique}-2"
        payload = {"products": [
            {"code": code1, "name": "Iter26 FP 1", "size": "600x600", "unit": "box", "sale_price": 450, "tax_percent": 18},
            {"code": code2, "name": "Iter26 FP 2", "size": "800x800", "unit": "box", "sale_price": 780, "tax_percent": 18},
        ]}
        r = requests.post(f"{BASE_URL}/api/org/finished-products/bulk", json=payload, headers=admin_hdr, timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["created"] == 2
        assert d["skipped_existing"] == 0

        r2 = requests.post(f"{BASE_URL}/api/org/finished-products/bulk", json=payload, headers=admin_hdr, timeout=30)
        assert r2.status_code == 200
        assert r2.json()["skipped_existing"] == 2


# ----------- Permissions -----------

class TestBulkPermissions:
    def test_get_permissions(self, admin_hdr):
        r = requests.get(f"{BASE_URL}/api/org/bulk-upload/permissions", headers=admin_hdr, timeout=20)
        assert r.status_code == 200
        d = r.json()
        assert "permissions" in d and "resources" in d
        assert isinstance(d["resources"], list) and "items" in d["resources"]

    def test_update_permissions_admin_only(self, admin_hdr):
        # get current
        cur = requests.get(f"{BASE_URL}/api/org/bulk-upload/permissions", headers=admin_hdr, timeout=20).json()["permissions"]
        new_perms = {k: list(v) for k, v in cur.items()}
        # ensure finance NOT in items list
        if "FINANCE_MANAGER" in new_perms.get("items", []):
            new_perms["items"] = [r for r in new_perms["items"] if r != "FINANCE_MANAGER"]
        r = requests.put(f"{BASE_URL}/api/org/bulk-upload/permissions",
                         json={"permissions": new_perms}, headers=admin_hdr, timeout=20)
        assert r.status_code == 200
        assert "FINANCE_MANAGER" not in r.json()["permissions"].get("items", [])

    def test_non_admin_forbidden_bulk_items(self, finance_hdr):
        # Ensure finance role has NO items permission (set by prior test)
        r = requests.post(f"{BASE_URL}/api/inventory/items/bulk",
                         json={"items": [{"sku": "XX-BLOCK", "name": "blocked"}]},
                         headers=finance_hdr, timeout=20)
        assert r.status_code == 403

    def test_non_admin_cannot_update_permissions(self, finance_hdr):
        r = requests.put(f"{BASE_URL}/api/org/bulk-upload/permissions",
                        json={"permissions": {}}, headers=finance_hdr, timeout=20)
        assert r.status_code == 403


# ----------- Share links -----------

class TestShareLinks:
    def _find_dispatch(self, hdr):
        r = requests.get(f"{BASE_URL}/api/org/dispatches", headers=hdr, timeout=20)
        if r.status_code != 200:
            return None
        arr = r.json()
        return arr[0] if arr else None

    def _find_po(self, hdr):
        r = requests.get(f"{BASE_URL}/api/purchase-orders", headers=hdr, timeout=20)
        if r.status_code != 200:
            r = requests.get(f"{BASE_URL}/api/procurement/purchase-orders", headers=hdr, timeout=20)
        if r.status_code != 200:
            return None
        arr = r.json()
        return arr[0] if arr else None

    def test_share_link_dispatch_invoice(self, admin_hdr):
        dsp = self._find_dispatch(admin_hdr)
        if not dsp:
            pytest.skip("No dispatch available for share test")
        r = requests.post(f"{BASE_URL}/api/org/documents/share-link",
                         json={"doc_type": "dispatch", "doc_id": dsp["id"], "kind": "invoice"},
                         headers=admin_hdr, timeout=20)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "token" in d and "path" in d and "expires_at" in d
        # Fetch public URL WITHOUT auth
        pub = requests.get(f"{BASE_URL}{d['path']}", timeout=30)
        assert pub.status_code == 200, f"public share failed: {pub.status_code} {pub.text[:200]}"
        assert "application/pdf" in pub.headers.get("content-type", "")
        assert pub.content[:4] == b"%PDF"

    def test_share_link_po(self, admin_hdr):
        po = self._find_po(admin_hdr)
        if not po:
            pytest.skip("No PO available for share test")
        r = requests.post(f"{BASE_URL}/api/org/documents/share-link",
                         json={"doc_type": "po", "doc_id": po["id"]},
                         headers=admin_hdr, timeout=20)
        assert r.status_code == 200
        d = r.json()
        pub = requests.get(f"{BASE_URL}{d['path']}", timeout=30)
        assert pub.status_code == 200
        assert pub.content[:4] == b"%PDF"

    def test_public_share_tampered_token(self):
        # completely garbage token
        r = requests.get(f"{BASE_URL}/api/public/share/notatoken.aa.bb", timeout=20)
        assert r.status_code == 401

    def test_share_link_invalid_doc_type(self, admin_hdr):
        r = requests.post(f"{BASE_URL}/api/org/documents/share-link",
                         json={"doc_type": "junk", "doc_id": "x"},
                         headers=admin_hdr, timeout=20)
        assert r.status_code == 400

    def test_share_link_dispatch_missing_kind(self, admin_hdr):
        r = requests.post(f"{BASE_URL}/api/org/documents/share-link",
                         json={"doc_type": "dispatch", "doc_id": "x"},
                         headers=admin_hdr, timeout=20)
        assert r.status_code == 400


# ----------- Regression: Auth + core -----------

class TestRegression:
    def test_org_admin_login(self):
        tok = _login(*ORG_ADMIN)
        r = requests.get(f"{BASE_URL}/api/auth/me", headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        assert r.status_code == 200
        d = r.json()
        role = d.get("role") or (d.get("user") or {}).get("role")
        assert role == "ORG_ADMIN"

    def test_super_admin_login(self):
        tok = _login(*SUPER_ADMIN)
        r = requests.get(f"{BASE_URL}/api/auth/me", headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        assert r.status_code == 200
        d = r.json()
        role = d.get("role") or (d.get("user") or {}).get("role")
        assert role == "SUPER_ADMIN"

    def test_finance_receivables(self, finance_hdr):
        # Finance manager should be able to load a finance resource
        for path in ("/api/org/finance/receivables", "/api/finance/receivables", "/api/receivables"):
            r = requests.get(f"{BASE_URL}{path}", headers=finance_hdr, timeout=15)
            if r.status_code == 200:
                return
        pytest.skip("No matching receivables endpoint found")
