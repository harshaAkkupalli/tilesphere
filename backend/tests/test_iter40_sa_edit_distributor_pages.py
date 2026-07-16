"""iter-40 backend regression suite

Covers the 4 user asks:
  1. Super Admin PATCH + DELETE on /api/admin/pending-registrations/{id}
  2. Distributor /api/distributor/profile GET + PATCH
  3. Distributor /api/distributor/catalog CRUD
  4. Vendor Catalog endpoints still return 200 (backend kept even though frontend sidebar entry removed)
  5. Role-based 403 checks across the new endpoints
  6. Confirmation login for vendortest / distributortest / SA / all 9 demo accounts
"""
import os
import time
import uuid
import pytest
import requests


def _load_backend_url():
    env_url = os.environ.get("REACT_APP_BACKEND_URL")
    if env_url:
        return env_url.rstrip("/")
    try:
        with open("/app/frontend/.env", "r") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    return line.strip().split("=", 1)[1].rstrip("/")
    except FileNotFoundError:
        pass
    raise RuntimeError("REACT_APP_BACKEND_URL not set and /app/frontend/.env not found")


BASE_URL = _load_backend_url()

SA_EMAIL = "admin@projexino.com"
SA_PASS = "Admin@123"
VT_EMAIL = "vendortest@projexino.com"
VT_PASS = "Demo@123"
DT_EMAIL = "distributortest@projexino.com"
DT_PASS = "Demo@123"
ORG_EMAIL = "org-admin@stonewave.example"
ORG_PASS = "Demo@123"

DEMO_ACCOUNTS = [
    ("admin@projexino.com", "Admin@123", "SUPER_ADMIN"),
    ("org-admin@stonewave.example", "Demo@123", "ORG_ADMIN"),
    ("procurement@stonewave.example", "Demo@123", "PROCUREMENT_MANAGER"),
    ("sales-manager@stonewave.example", "Demo@123", "SALES_MANAGER"),
    ("sales-exec1@stonewave.example", "Demo@123", "SALES_EXECUTIVE"),
    ("distributor@stonewave.example", "Demo@123", "DISTRIBUTOR"),
    ("warehouse@stonewave.example", "Demo@123", "WAREHOUSE_MANAGER"),
    ("dealer@morbihub.example", "Demo@123", "DEALER"),
    ("demo-vendor@ceranexus.com", "Demo@123", "VENDOR_ADMIN"),
]


# --------------------------- helpers ---------------------------

def _login(email, password):
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": email, "password": password},
        timeout=15,
    )
    return r


def _auth_headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def sa_token():
    r = _login(SA_EMAIL, SA_PASS)
    assert r.status_code == 200, f"SA login failed: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def vendor_token():
    r = _login(VT_EMAIL, VT_PASS)
    assert r.status_code == 200, f"Vendor login failed: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def distributor_token():
    r = _login(DT_EMAIL, DT_PASS)
    assert r.status_code == 200, f"Distributor login failed: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def org_admin_token():
    r = _login(ORG_EMAIL, ORG_PASS)
    assert r.status_code == 200, f"OrgAdmin login failed: {r.status_code} {r.text}"
    return r.json()["token"]


# --------------------------- STAGE 6 login regression ---------------------------

@pytest.mark.parametrize("email,password,expected_role", DEMO_ACCOUNTS)
def test_stage6_all_demo_accounts_login(email, password, expected_role):
    r = _login(email, password)
    assert r.status_code == 200, f"{email} login failed: {r.status_code} {r.text}"
    data = r.json()
    assert data["user"]["role"] == expected_role


def test_stage6_vendortest_login():
    r = _login(VT_EMAIL, VT_PASS)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["user"]["role"] == "VENDOR_ADMIN"
    assert data["user"]["tenant_slug"] == "projexinovendor-test"


def test_stage6_distributortest_login():
    r = _login(DT_EMAIL, DT_PASS)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["user"]["role"] == "DISTRIBUTOR"
    assert data["user"]["tenant_slug"] == "projexinodist-test"


# --------------------------- STAGE 1 & 2: SA Edit/Delete Registration ---------------------------

def _create_registration():
    """Create a pending registration for editing/deleting.
    NOTE: Use lowercase email — the register endpoint stores the email as-submitted, and
    admin_approve_registration passes it verbatim to db.users, whereas /auth/login lowercases
    the lookup key. Mixed-case emails silently break login (see code_review_comments).
    """
    email = f"test_iter40_{uuid.uuid4().hex[:8]}@bugtestco.com"
    payload = {
        "portal": "ORGANIZATION",
        "plan_code": "TRIAL_ORG",
        "billing_cycle": "TRIAL",
        "company_name": "TEST_iter40 Co",
        "contact_name": "Test User",
        "email": email,
        "phone": "9999900000",
        "address": "Test Address 1",
        "gstin": "22AAAAA0000A1Z5",
        "message": "iter40 automated test",
    }
    r = requests.post(f"{BASE_URL}/api/public/register/init", json=payload, timeout=15)
    assert r.status_code == 200, f"register failed: {r.status_code} {r.text}"
    return r.json()["registration_id"], email


def test_stage1_sa_edit_registration_persists(sa_token):
    reg_id, email = _create_registration()
    new_phone = "9111122222"
    new_contact = "Edited Contact"
    new_company = "TEST_iter40 Edited"
    r = requests.patch(
        f"{BASE_URL}/api/admin/pending-registrations/{reg_id}",
        headers=_auth_headers(sa_token),
        json={"phone": new_phone, "contact_name": new_contact, "company_name": new_company},
        timeout=15,
    )
    assert r.status_code == 200, f"PATCH failed: {r.status_code} {r.text}"
    data = r.json()
    assert data["phone"] == new_phone
    assert data["contact_name"] == new_contact
    assert data["company_name"] == new_company

    # GET verify persisted
    lst = requests.get(
        f"{BASE_URL}/api/admin/pending-registrations",
        headers=_auth_headers(sa_token), timeout=15,
    )
    assert lst.status_code == 200
    match = next((x for x in lst.json() if x["id"] == reg_id), None)
    assert match is not None
    assert match["phone"] == new_phone
    assert match["contact_name"] == new_contact
    assert match["company_name"] == new_company


def test_stage1_sa_edit_empty_body_400(sa_token):
    reg_id, _ = _create_registration()
    r = requests.patch(
        f"{BASE_URL}/api/admin/pending-registrations/{reg_id}",
        headers=_auth_headers(sa_token),
        json={},
        timeout=15,
    )
    assert r.status_code == 400


def test_stage1_sa_edit_nonexistent_404(sa_token):
    r = requests.patch(
        f"{BASE_URL}/api/admin/pending-registrations/does-not-exist-{uuid.uuid4().hex}",
        headers=_auth_headers(sa_token),
        json={"phone": "9000000000"},
        timeout=15,
    )
    assert r.status_code == 404


def test_stage2_sa_delete_registration(sa_token):
    reg_id, _ = _create_registration()
    r = requests.delete(
        f"{BASE_URL}/api/admin/pending-registrations/{reg_id}",
        headers=_auth_headers(sa_token),
        timeout=15,
    )
    assert r.status_code == 200, f"DELETE failed: {r.status_code} {r.text}"
    body = r.json()
    assert body.get("ok") is True
    assert body.get("deleted_registration_id") == reg_id
    # Confirm row is gone
    lst = requests.get(
        f"{BASE_URL}/api/admin/pending-registrations",
        headers=_auth_headers(sa_token), timeout=15,
    )
    assert not any(x["id"] == reg_id for x in lst.json())


def test_stage2_sa_delete_nonexistent_404(sa_token):
    r = requests.delete(
        f"{BASE_URL}/api/admin/pending-registrations/nope-{uuid.uuid4().hex}",
        headers=_auth_headers(sa_token), timeout=15,
    )
    assert r.status_code == 404


def test_stage2_delete_approved_preserves_tenant(sa_token):
    """When a registration is APPROVED (provisioned tenant + user), deleting the reg row must
    NOT delete the tenant."""
    # 1. create + approve
    reg_id, email = _create_registration()
    approve = requests.post(
        f"{BASE_URL}/api/admin/pending-registrations/{reg_id}/approve",
        headers={"Authorization": f"Bearer {sa_token}"},
        timeout=30,
    )
    assert approve.status_code == 200, f"approve failed: {approve.status_code} {approve.text}"
    approved = approve.json()
    tenant_slug = approved.get("tenant_slug")
    temp_password = approved.get("temp_password")
    assert tenant_slug and temp_password

    # Sanity — user CAN log in with temp password BEFORE delete
    time.sleep(0.5)
    pre = _login(email, temp_password)
    assert pre.status_code == 200, f"pre-delete login should work: {pre.status_code} {pre.text}"
    pre_tenant_id = pre.json()["tenant"]["id"]

    # 2. delete registration
    d = requests.delete(
        f"{BASE_URL}/api/admin/pending-registrations/{reg_id}",
        headers=_auth_headers(sa_token), timeout=15,
    )
    assert d.status_code == 200

    # 3. verify user + tenant STILL exist in DB via /admin listings
    # Try login again — should still work if only the registration row was deleted.
    time.sleep(0.5)
    lr = _login(email, temp_password)
    assert lr.status_code == 200, f"post-delete login should still work (tenant must be preserved): {lr.status_code} {lr.text}"
    assert lr.json()["tenant"]["id"] == pre_tenant_id


# --------------------------- STAGE 3: Distributor Profile ---------------------------

def test_stage3_distributor_profile_get(distributor_token):
    r = requests.get(f"{BASE_URL}/api/distributor/profile",
                     headers=_auth_headers(distributor_token), timeout=15)
    assert r.status_code == 200, f"{r.status_code} {r.text}"
    data = r.json()
    assert "id" in data


def test_stage3_distributor_profile_patch_persists(distributor_token):
    new_company = f"TEST_iter40 Distco {uuid.uuid4().hex[:6]}"
    new_color = "#ff6600"
    r = requests.patch(
        f"{BASE_URL}/api/distributor/profile",
        headers=_auth_headers(distributor_token),
        json={"company_name": new_company, "primary_color": new_color},
        timeout=15,
    )
    assert r.status_code == 200, f"{r.status_code} {r.text}"

    # Reload
    g = requests.get(f"{BASE_URL}/api/distributor/profile",
                     headers=_auth_headers(distributor_token), timeout=15)
    assert g.status_code == 200
    doc = g.json()
    branding = doc.get("branding") or {}
    assert branding.get("company_name") == new_company
    assert branding.get("primary_color") == new_color


# --------------------------- STAGE 4: Distributor Catalog CRUD ---------------------------

def test_stage4_distributor_catalog_crud(distributor_token):
    # LIST
    lst = requests.get(f"{BASE_URL}/api/distributor/catalog",
                       headers=_auth_headers(distributor_token), timeout=15)
    assert lst.status_code == 200
    initial_len = len(lst.json())

    # CREATE
    payload = {
        "name": f"TEST_iter40 Tile {uuid.uuid4().hex[:6]}",
        "tile_size": "600x600",
        "finish": "matte",
        "batch_number": f"B{uuid.uuid4().hex[:6]}",
        "shade_code": "SH-01",
        "grade": "A",
        "boxes_available": 55,
        "pallets_available": 4,
        "price_per_box": 799.5,
        "description": "iter40 test tile",
    }
    c = requests.post(f"{BASE_URL}/api/distributor/catalog",
                      headers=_auth_headers(distributor_token),
                      json=payload, timeout=15)
    assert c.status_code == 200, f"create failed: {c.status_code} {c.text}"
    item = c.json()
    item_id = item["id"]
    assert item["name"] == payload["name"]
    assert item["price_per_box"] == payload["price_per_box"]

    # LIST again — must include new item
    lst2 = requests.get(f"{BASE_URL}/api/distributor/catalog",
                        headers=_auth_headers(distributor_token), timeout=15)
    assert lst2.status_code == 200
    assert any(x["id"] == item_id for x in lst2.json())
    assert len(lst2.json()) == initial_len + 1

    # DELETE
    d = requests.delete(f"{BASE_URL}/api/distributor/catalog/{item_id}",
                        headers=_auth_headers(distributor_token), timeout=15)
    assert d.status_code == 200
    assert d.json().get("ok") is True

    # Verify removed
    lst3 = requests.get(f"{BASE_URL}/api/distributor/catalog",
                        headers=_auth_headers(distributor_token), timeout=15)
    assert not any(x["id"] == item_id for x in lst3.json())


def test_stage4_distributor_delete_nonexistent_404(distributor_token):
    r = requests.delete(
        f"{BASE_URL}/api/distributor/catalog/nope-{uuid.uuid4().hex}",
        headers=_auth_headers(distributor_token), timeout=15,
    )
    assert r.status_code == 404


# --------------------------- STAGE 5: Vendor Catalog backend still works ---------------------------

def test_stage5_vendor_catalog_backend_still_active(vendor_token):
    """The frontend sidebar removed the Catalog entry, but backend endpoint should still work
    (Overview KPI card reads count)."""
    r = requests.get(f"{BASE_URL}/api/vendor/catalog",
                     headers=_auth_headers(vendor_token), timeout=15)
    assert r.status_code == 200, f"{r.status_code} {r.text}"
    assert isinstance(r.json(), list)


# --------------------------- STAGE 7: Role-based 403 gating ---------------------------

def test_stage7_vendor_forbidden_on_distributor_profile(vendor_token):
    r = requests.get(f"{BASE_URL}/api/distributor/profile",
                     headers=_auth_headers(vendor_token), timeout=15)
    assert r.status_code == 403


def test_stage7_vendor_forbidden_on_distributor_catalog(vendor_token):
    r = requests.get(f"{BASE_URL}/api/distributor/catalog",
                     headers=_auth_headers(vendor_token), timeout=15)
    assert r.status_code == 403


def test_stage7_org_admin_forbidden_on_distributor_profile(org_admin_token):
    r = requests.get(f"{BASE_URL}/api/distributor/profile",
                     headers=_auth_headers(org_admin_token), timeout=15)
    assert r.status_code == 403


def test_stage7_org_admin_forbidden_on_distributor_catalog(org_admin_token):
    r = requests.get(f"{BASE_URL}/api/distributor/catalog",
                     headers=_auth_headers(org_admin_token), timeout=15)
    assert r.status_code == 403


def test_stage7_non_sa_forbidden_on_reg_delete(distributor_token):
    r = requests.delete(
        f"{BASE_URL}/api/admin/pending-registrations/some-id",
        headers=_auth_headers(distributor_token), timeout=15,
    )
    assert r.status_code == 403


def test_stage7_non_sa_forbidden_on_reg_patch(vendor_token):
    r = requests.patch(
        f"{BASE_URL}/api/admin/pending-registrations/some-id",
        headers=_auth_headers(vendor_token),
        json={"phone": "9000000000"},
        timeout=15,
    )
    assert r.status_code == 403


# --------------------------- STAGE 8: Regression sanity ---------------------------

def test_stage8_trial_org_effective_plan_still_full(sa_token):
    """Iter-38 fix — TRIAL_ORG for haaharshavardhan85 gets ENTERPRISE modules."""
    lr = _login("haaharshavardhan85@gmail.com", "Demo@123")
    assert lr.status_code == 200
    tok = lr.json()["token"]
    r = requests.get(f"{BASE_URL}/api/org/effective-plan",
                     headers=_auth_headers(tok), timeout=15)
    assert r.status_code == 200
    data = r.json()
    modules = data.get("enabled_modules") or []
    assert len(modules) >= 8, f"Expected >=8 modules on trial-plan, got {len(modules)}"


def test_stage8_procurement_grn_endpoint_healthy(org_admin_token):
    r = requests.get(f"{BASE_URL}/api/procurement/grn",
                     headers=_auth_headers(org_admin_token), timeout=15)
    assert r.status_code == 200


def test_stage8_duplicate_email_guard():
    """Registering an already-registered email should return 409."""
    payload = {
        "portal": "ORGANIZATION",
        "plan_code": "TRIAL_ORG",
        "billing_cycle": "TRIAL",
        "company_name": "TEST_iter40 Dup",
        "contact_name": "Dup User",
        "email": ORG_EMAIL,
        "phone": "9000000001",
        "address": "Dup Addr",
    }
    r = requests.post(f"{BASE_URL}/api/public/register/init", json=payload, timeout=15)
    assert r.status_code == 409, f"expected 409 for duplicate, got {r.status_code} {r.text}"
