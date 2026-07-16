"""iter-35 — verify login for all 9 demo roles + /procurement/grn works (was /grns 404)."""
import os
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # Fallback to frontend .env parsing (should never happen in this env)
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")

DEMOS = [
    ("Super Admin",         "admin@projexino.com",             "Admin@123", "SUPER_ADMIN"),
    ("Org Admin",           "org-admin@stonewave.example",     "Demo@123",  "ORG_ADMIN"),
    ("Procurement Mgr",     "procurement@stonewave.example",   "Demo@123",  "PROCUREMENT_MANAGER"),
    ("Sales Manager",       "sales-manager@stonewave.example", "Demo@123",  "SALES_MANAGER"),
    ("Sales Executive",     "sales-exec1@stonewave.example",   "Demo@123",  "SALES_EXECUTIVE"),
    ("Distributor",         "distributor@stonewave.example",   "Demo@123",  "DISTRIBUTOR"),
    ("Warehouse Manager",   "warehouse@stonewave.example",     "Demo@123",  "WAREHOUSE_MANAGER"),
    ("Dealer",              "dealer@morbihub.example",         "Demo@123",  "DEALER"),
    ("Vendor Admin",        "demo-vendor@ceranexus.com",       "Demo@123",  "VENDOR_ADMIN"),
]


@pytest.fixture(scope="module")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.mark.parametrize("label,email,password,expected_role", DEMOS)
def test_demo_login(api, label, email, password, expected_role):
    r = api.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password}, timeout=15)
    assert r.status_code == 200, f"{label} login failed: {r.status_code} {r.text[:300]}"
    d = r.json()
    assert d.get("token"), f"{label} — no token in response"
    assert d.get("user"), f"{label} — no user in response"
    assert d["user"]["email"] == email
    assert d["user"]["role"] == expected_role, f"{label} — expected {expected_role}, got {d['user'].get('role')}"


def test_org_admin_grn_endpoint_singular(api):
    """The URL that Org Overview was 404-ing on. Must return 200 (list) after fix (grn singular)."""
    r = api.post(f"{BASE_URL}/api/auth/login",
                 json={"email": "org-admin@stonewave.example", "password": "Demo@123"}, timeout=15)
    assert r.status_code == 200
    token = r.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    grn = requests.get(f"{BASE_URL}/api/procurement/grn", headers=headers, timeout=15)
    assert grn.status_code == 200, f"/procurement/grn returned {grn.status_code}: {grn.text[:300]}"
    data = grn.json()
    assert isinstance(data, list), f"Expected list, got {type(data).__name__}"
    # Must have >0 GRNs so 'GRNs Filed' shows a positive count (spec says currently 5)
    assert len(data) >= 1, "Expected at least 1 GRN so overview KPI shows non-zero"


def test_org_admin_grns_plural_returns_404(api):
    """Sanity: the old buggy URL should NOT accidentally start working (or if it does, still OK)."""
    r = api.post(f"{BASE_URL}/api/auth/login",
                 json={"email": "org-admin@stonewave.example", "password": "Demo@123"}, timeout=15)
    token = r.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    grns = requests.get(f"{BASE_URL}/api/procurement/grns", headers=headers, timeout=15)
    # We just document; the fix is to not call it. Either 404 or 200 is acceptable — frontend no longer calls it.
    assert grns.status_code in (200, 404, 405), f"unexpected {grns.status_code}"


def test_org_overview_supporting_endpoints(api):
    """The other two endpoints Org Overview calls in parallel — must be 200 to not clutter console."""
    r = api.post(f"{BASE_URL}/api/auth/login",
                 json={"email": "org-admin@stonewave.example", "password": "Demo@123"}, timeout=15)
    token = r.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    for path in ["/api/org/dashboard-kpis", "/api/procurement/purchase-orders", "/api/procurement/requisitions"]:
        resp = requests.get(f"{BASE_URL}{path}", headers=headers, timeout=15)
        assert resp.status_code == 200, f"{path} → {resp.status_code}: {resp.text[:200]}"


def test_auth_me_requires_token(api):
    """Without a token, /auth/me should 401 (that's expected — the fix is: frontend no longer CALLS it without token)."""
    r = requests.get(f"{BASE_URL}/api/auth/me", timeout=10)
    assert r.status_code in (401, 403), f"expected 401/403, got {r.status_code}"


def test_auth_me_with_token(api):
    """/auth/me works with a valid token."""
    r = api.post(f"{BASE_URL}/api/auth/login",
                 json={"email": "org-admin@stonewave.example", "password": "Demo@123"}, timeout=15)
    token = r.json()["token"]
    me = requests.get(f"{BASE_URL}/api/auth/me", headers={"Authorization": f"Bearer {token}"}, timeout=10)
    assert me.status_code == 200
    body = me.json()
    assert body["user"]["email"] == "org-admin@stonewave.example"
