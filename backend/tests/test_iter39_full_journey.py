"""iter-39: End-to-end SELF-SERVE onboarding funnel validation (all 9 stages)."""
import os, uuid, pytest, requests

BASE = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE}/api"
SA = {"email": "admin@projexino.com", "password": "Admin@123"}
ORG_ADMIN_TRIAL = {"email": "haaharshavardhan85@gmail.com", "password": "Demo@123"}
VENDOR_ADMIN_TRIAL = {"email": "harsha@projexino.com", "password": "Demo@123"}


def _login(creds):
    r = requests.post(f"{API}/auth/login", json=creds, timeout=30)
    assert r.status_code == 200, f"login failed for {creds['email']}: {r.status_code} {r.text[:300]}"
    j = r.json()
    return j["token"], j["user"], j.get("tenant")


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


# ---------- STAGE 1/2/3: register + SA approval (fresh ORG) ----------
@pytest.fixture(scope="module")
def sa_token():
    tok, _, _ = _login(SA)
    return tok


@pytest.fixture(scope="module")
def fresh_org(sa_token):
    email = f"iter39-org-{uuid.uuid4().hex[:8]}@bugtestco.com"
    r = requests.post(f"{API}/public/register/init", json={
        "portal": "ORGANIZATION", "plan_code": "TRIAL_ORG", "billing_cycle": "TRIAL",
        "company_name": f"Iter39 Org {uuid.uuid4().hex[:6]}", "contact_name": "Iter39 Tester",
        "email": email, "phone": "9999900000",
    }, timeout=30)
    assert r.status_code == 200, f"init: {r.status_code} {r.text[:300]}"
    reg = r.json()
    assert reg["status"] == "PENDING_APPROVAL"
    ap = requests.post(f"{API}/admin/pending-registrations/{reg['registration_id']}/approve",
                       headers=_h(sa_token), timeout=30)
    assert ap.status_code == 200, f"approve: {ap.status_code} {ap.text[:300]}"
    j = ap.json()
    assert j.get("tenant_slug") and j.get("temp_password") and j.get("custom_url")
    login = requests.post(f"{API}/auth/login", json={"email": email, "password": j["temp_password"]}, timeout=30)
    assert login.status_code == 200, f"login-tmp: {login.status_code} {login.text[:300]}"
    return {
        "email": email, "password": j["temp_password"], "token": login.json()["token"],
        "tenant_slug": j["tenant_slug"], "custom_url": j["custom_url"],
        "user": login.json()["user"], "tenant": login.json()["tenant"], "reg_id": reg["registration_id"],
    }


def test_stage1_2_3_org_registration_and_approval(fresh_org):
    assert fresh_org["user"]["role"] == "ORG_ADMIN"
    assert fresh_org["tenant"]["slug"] == fresh_org["tenant_slug"]


def test_stage3_vendor_registration(sa_token):
    email = f"iter39-vend-{uuid.uuid4().hex[:8]}@bugtestco.com"
    r = requests.post(f"{API}/public/register/init", json={
        "portal": "VENDOR", "plan_code": "TRIAL_VENDOR", "billing_cycle": "TRIAL",
        "company_name": f"Iter39 Vend {uuid.uuid4().hex[:6]}", "contact_name": "V Tester",
        "email": email,
    }, timeout=30)
    assert r.status_code == 200, r.text[:300]
    reg_id = r.json()["registration_id"]
    ap = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve", headers=_h(sa_token), timeout=30)
    assert ap.status_code == 200
    j = ap.json()
    login = requests.post(f"{API}/auth/login", json={"email": email, "password": j["temp_password"]}, timeout=30)
    assert login.status_code == 200
    assert login.json()["user"]["role"] == "VENDOR_ADMIN"


def test_stage3_dist_registration(sa_token):
    email = f"iter39-dist-{uuid.uuid4().hex[:8]}@bugtestco.com"
    r = requests.post(f"{API}/public/register/init", json={
        "portal": "DISTRIBUTOR", "plan_code": "TRIAL_DIST", "billing_cycle": "TRIAL",
        "company_name": f"Iter39 Dist {uuid.uuid4().hex[:6]}", "contact_name": "D Tester",
        "email": email,
    }, timeout=30)
    assert r.status_code == 200, r.text[:300]
    reg_id = r.json()["registration_id"]
    ap = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve", headers=_h(sa_token), timeout=30)
    assert ap.status_code == 200
    j = ap.json()
    login = requests.post(f"{API}/auth/login", json={"email": email, "password": j["temp_password"]}, timeout=30)
    assert login.status_code == 200
    assert login.json()["user"]["role"] == "DISTRIBUTOR"


# ---------- STAGE 4: login already covered ----------


# ---------- STAGE 5: sidebar/plan gating via /api/org/effective-plan ----------
def test_stage5_effective_plan_trial_org(fresh_org):
    r = requests.get(f"{API}/org/effective-plan", headers=_h(fresh_org["token"]), timeout=30)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    mods = j.get("enabled_modules") or j.get("modules") or []
    # Trial resolves to enterprise; expect at least 8+ modules
    assert len(mods) >= 8, f"expected trial→enterprise modules, got {len(mods)}: {mods}"


# ---------- STAGE 6/7: CRUD for ORG_ADMIN ----------
def test_stage7_crud_org_customers(fresh_org):
    r = requests.post(f"{API}/org/customers", headers=_h(fresh_org["token"]),
                      json={"name": f"TEST_Cust_{uuid.uuid4().hex[:6]}", "email": "c@x.com"}, timeout=30)
    assert r.status_code in (200, 201), f"{r.status_code} {r.text[:300]}"
    lst = requests.get(f"{API}/org/customers", headers=_h(fresh_org["token"]), timeout=30)
    assert lst.status_code == 200 and any("TEST_Cust_" in (c.get("name") or "") for c in lst.json())


def test_stage7_crud_org_vendors(fresh_org):
    r = requests.post(f"{API}/org/vendors", headers=_h(fresh_org["token"]),
                      json={"name": f"TEST_Vend_{uuid.uuid4().hex[:6]}", "email": "v@x.com"}, timeout=30)
    assert r.status_code in (200, 201), f"{r.status_code} {r.text[:300]}"


def test_stage7_crud_org_users_invite(fresh_org):
    r = requests.post(f"{API}/org/users", headers=_h(fresh_org["token"]),
                      json={"email": f"invited-{uuid.uuid4().hex[:6]}@bugtestco.com",
                            "full_name": "TEST User", "role": "PURCHASE_MANAGER"}, timeout=30)
    assert r.status_code in (200, 201), f"{r.status_code} {r.text[:300]}"


def test_stage7_crud_pr(fresh_org):
    r = requests.post(f"{API}/procurement/requisitions", headers=_h(fresh_org["token"]),
                      json={"title": f"TEST_PR_{uuid.uuid4().hex[:6]}",
                            "lines": [{"item_name": "Cement", "quantity": 10, "unit": "bag", "estimated_price": 350}]}, timeout=30)
    assert r.status_code in (200, 201), f"{r.status_code} {r.text[:300]}"


def test_stage7_crud_role(fresh_org):
    r = requests.post(f"{API}/roles", headers=_h(fresh_org["token"]),
                      json={"name": f"TEST_Role_{uuid.uuid4().hex[:6]}", "description": "test",
                            "permissions": ["*"]}, timeout=30)
    assert r.status_code in (200, 201), f"{r.status_code} {r.text[:300]}"


# ---------- STAGE 7: VENDOR catalog (use existing demo) ----------
def test_stage7_vendor_catalog():
    tok, _, _ = _login({"email": "demo-vendor@ceranexus.com", "password": "Demo@123"})
    r = requests.post(f"{API}/vendor/catalog", headers=_h(tok),
                      json={"name": f"TEST_Tile_{uuid.uuid4().hex[:6]}", "tile_size": "600x600mm",
                            "finish": "Matte", "batch_number": "B1", "shade_code": "S1",
                            "grade": "Premium", "boxes_available": 10, "price_per_box": 500}, timeout=30)
    assert r.status_code in (200, 201), f"{r.status_code} {r.text[:300]}"


# ---------- STAGE 7: DISTRIBUTOR ----------
def test_stage7_dist_dealer_and_route():
    tok, _, _ = _login({"email": "distributor@stonewave.example", "password": "Demo@123"})
    r = requests.post(f"{API}/sales/dealers", headers=_h(tok),
                      json={"name": f"TEST_Dealer_{uuid.uuid4().hex[:6]}", "email": "d@x.com",
                            "region": "West"}, timeout=30)
    assert r.status_code in (200, 201), f"dealer: {r.status_code} {r.text[:300]}"
    r2 = requests.post(f"{API}/distributor/routes", headers=_h(tok),
                       json={"name": f"TEST_Route_{uuid.uuid4().hex[:6]}", "region": "West",
                             "origin": "Mumbai", "destination": "Pune"}, timeout=30)
    assert r2.status_code in (200, 201), f"route: {r2.status_code} {r2.text[:300]}"


# ---------- STAGE 8: downloads/exports for ORG_ADMIN (use existing trial tenant) ----------
def test_stage8_po_pdf_export():
    tok, _, _ = _login(ORG_ADMIN_TRIAL)
    # get first PO
    r = requests.get(f"{API}/procurement/purchase-orders", headers=_h(tok), timeout=30)
    assert r.status_code == 200
    pos = r.json()
    if not pos:
        # create one
        cr = requests.post(f"{API}/procurement/purchase-orders", headers=_h(tok),
                           json={"title": "TEST_PO_iter39", "vendor_name": "TEST Vend",
                                 "lines": [{"item_name": "X", "quantity": 1, "unit": "u", "unit_price": 100}]}, timeout=30)
        assert cr.status_code in (200, 201), cr.text[:300]
        po_id = cr.json()["id"]
    else:
        po_id = pos[0]["id"]
    pdf = requests.get(f"{API}/procurement/purchase-orders/{po_id}/pdf",
                       headers={"Authorization": f"Bearer {tok}"}, timeout=60)
    assert pdf.status_code == 200, f"pdf: {pdf.status_code} {pdf.text[:200]}"
    assert "pdf" in pdf.headers.get("content-type", "").lower(), pdf.headers.get("content-type")
    assert len(pdf.content) > 500


# ---------- STAGE 9: regression — all 9 demo logins ----------
@pytest.mark.parametrize("creds", [
    ("admin@projexino.com", "Admin@123"),
    ("org-admin@stonewave.example", "Demo@123"),
    ("procurement@stonewave.example", "Demo@123"),
    ("sales-manager@stonewave.example", "Demo@123"),
    ("sales-exec1@stonewave.example", "Demo@123"),
    ("distributor@stonewave.example", "Demo@123"),
    ("warehouse@stonewave.example", "Demo@123"),
    ("dealer@morbihub.example", "Demo@123"),
    ("demo-vendor@ceranexus.com", "Demo@123"),
])
def test_stage9_demo_logins(creds):
    r = requests.post(f"{API}/auth/login", json={"email": creds[0], "password": creds[1]}, timeout=30)
    assert r.status_code == 200, f"{creds[0]}: {r.status_code} {r.text[:200]}"
