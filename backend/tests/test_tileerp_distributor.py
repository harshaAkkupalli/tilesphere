"""
Iteration-9 backend tests — Distributor Portal + iter-8 regression.

Covers:
- Distributor login + RBAC
- KPIs (12 keys, total_dealers=2)
- Logistics CRUD (vehicles, drivers, routes)
- Shipment assignment cross-module side effect (dealer_order → DISPATCHED)
- Dealer pricing tier + credit limit update
- Regional BI structure
- iter-8 regression: dealer catalog title/mrp/dealer_price/image_url, dealer KPI credit_limit=500000, cart enrichment
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"

CREDS = {
    "distributor": ("distributor@stonewave.example", "Demo@123"),
    "dealer":      ("dealer@morbihub.example",      "Demo@123"),
    "org_admin":   ("org-admin@stonewave.example",  "Demo@123"),
    "sales_mgr":   ("sales-manager@stonewave.example", "Demo@123"),
}


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
    assert r.status_code == 200, f"login {email} failed: {r.status_code} {r.text}"
    j = r.json()
    return j.get("access_token") or j["token"]


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


# ---------- session-scoped tokens ----------
@pytest.fixture(scope="session")
def tok_dist():
    return _login(*CREDS["distributor"])


@pytest.fixture(scope="session")
def tok_dealer():
    return _login(*CREDS["dealer"])


@pytest.fixture(scope="session")
def tok_orgadmin():
    return _login(*CREDS["org_admin"])


@pytest.fixture(scope="session")
def tok_smgr():
    return _login(*CREDS["sales_mgr"])


# =============================================================================
# Auth + role for the new distributor user
# =============================================================================
class TestDistributorAuth:
    def test_login_returns_token_and_role(self):
        r = requests.post(f"{API}/auth/login",
                          json={"email": CREDS["distributor"][0], "password": CREDS["distributor"][1]},
                          timeout=20)
        assert r.status_code == 200
        j = r.json()
        tok = j.get("access_token") or j.get("token")
        assert tok and len(tok) > 10
        # role check
        me = requests.get(f"{API}/auth/me", headers=_h(tok), timeout=20)
        assert me.status_code == 200
        body = me.json()
        role = (body.get("user") or {}).get("role") or body.get("role")
        assert role == "DISTRIBUTOR", body


# =============================================================================
# KPIs
# =============================================================================
class TestDistributorKPIs:
    REQUIRED = {
        "todays_orders", "pending_orders", "total_dealers", "monthly_sales",
        "outstanding", "available_inventory", "low_stock_alerts",
        "shipments_in_transit", "returns_pending", "monthly_target",
        "target_achievement_pct", "regional_revenue",
    }

    def test_kpis_returns_all_12_keys(self, tok_dist):
        r = requests.get(f"{API}/distributor/kpis", headers=_h(tok_dist), timeout=20)
        assert r.status_code == 200
        data = r.json()
        missing = self.REQUIRED - set(data.keys())
        assert not missing, f"Missing KPI keys: {missing}"

    def test_kpis_total_dealers_is_two(self, tok_dist):
        r = requests.get(f"{API}/distributor/kpis", headers=_h(tok_dist), timeout=20)
        assert r.status_code == 200
        assert r.json()["total_dealers"] == 2


# =============================================================================
# Logistics CRUD
# =============================================================================
class TestLogisticsCRUD:
    def test_create_and_list_vehicle(self, tok_dist):
        payload = {"plate": "MH-12-AB-1234", "capacity_tons": 8, "model": "Tata 407"}
        c = requests.post(f"{API}/distributor/vehicles", headers=_h(tok_dist), json=payload, timeout=20)
        assert c.status_code in (200, 201), c.text
        v = c.json()
        assert v["plate"] == "MH-12-AB-1234"
        assert "id" in v

        g = requests.get(f"{API}/distributor/vehicles", headers=_h(tok_dist), timeout=20)
        assert g.status_code == 200
        plates = [x["plate"] for x in g.json()]
        assert "MH-12-AB-1234" in plates

    def test_create_and_list_driver(self, tok_dist):
        payload = {"name": "TEST_Ramesh Kumar", "phone": "+91 90000 11111", "licence_no": "MH-12-9999"}
        c = requests.post(f"{API}/distributor/drivers", headers=_h(tok_dist), json=payload, timeout=20)
        assert c.status_code in (200, 201), c.text
        assert c.json()["name"] == "TEST_Ramesh Kumar"

        g = requests.get(f"{API}/distributor/drivers", headers=_h(tok_dist), timeout=20)
        assert g.status_code == 200
        assert any(x["name"] == "TEST_Ramesh Kumar" for x in g.json())

    def test_create_and_list_route(self, tok_dist):
        payload = {"name": "TEST_Morbi-Mumbai", "origin": "Morbi",
                   "destinations": ["Surat", "Mumbai"], "distance_km": 600, "eta_hours": 12}
        c = requests.post(f"{API}/distributor/routes", headers=_h(tok_dist), json=payload, timeout=20)
        assert c.status_code in (200, 201), c.text
        assert c.json()["name"] == "TEST_Morbi-Mumbai"

        g = requests.get(f"{API}/distributor/routes", headers=_h(tok_dist), timeout=20)
        assert g.status_code == 200


# =============================================================================
# Dealer pricing tier update
# =============================================================================
class TestDealerPricing:
    def test_invalid_dealer_returns_404(self, tok_dist):
        r = requests.post(f"{API}/distributor/dealer-pricing", headers=_h(tok_dist),
                          json={"dealer_id": "does-not-exist", "pricing_tier": "PLATINUM", "credit_limit": 100},
                          timeout=20)
        assert r.status_code == 404

    def test_update_dealer_pricing_persists(self, tok_dist, tok_orgadmin):
        # find Morbi dealer id via sales dealers listing (org-admin has access)
        ls = requests.get(f"{API}/sales/dealers", headers=_h(tok_orgadmin), timeout=20)
        assert ls.status_code == 200
        dealers = ls.json()
        morbi = next((d for d in dealers if d.get("code") == "DLR-001"), None)
        assert morbi, f"DLR-001 not found in {[d.get('code') for d in dealers]}"

        # set PLATINUM + 1000000
        r = requests.post(f"{API}/distributor/dealer-pricing", headers=_h(tok_dist),
                          json={"dealer_id": morbi["id"], "pricing_tier": "PLATINUM", "credit_limit": 1000000},
                          timeout=20)
        assert r.status_code == 200, r.text

        # verify via reload
        ls2 = requests.get(f"{API}/sales/dealers", headers=_h(tok_orgadmin), timeout=20)
        morbi2 = next(d for d in ls2.json() if d.get("code") == "DLR-001")
        assert morbi2.get("pricing_tier") == "PLATINUM"
        assert morbi2.get("credit_limit") == 1000000

        # restore to GOLD for downstream tests / regression
        requests.post(f"{API}/distributor/dealer-pricing", headers=_h(tok_dist),
                      json={"dealer_id": morbi["id"], "pricing_tier": "GOLD", "credit_limit": 500000},
                      timeout=20)


# =============================================================================
# Shipment assignment auto-advances dealer order → DISPATCHED
# =============================================================================
class TestShipmentAssignment:
    def test_assign_shipment_advances_dealer_order(self, tok_dist, tok_dealer):
        # 1. Find a product the dealer can order
        cat = requests.get(f"{API}/dealer/catalog", headers=_h(tok_dealer), timeout=20).json()
        assert isinstance(cat, list) and len(cat) > 0, "Dealer catalog is empty"
        prod = cat[0]

        # 2. Dealer places an order (cart → checkout)
        requests.post(f"{API}/dealer/cart", headers=_h(tok_dealer),
                      json={"product_id": prod["id"], "qty": 1}, timeout=20)
        place = requests.post(f"{API}/dealer/orders", headers=_h(tok_dealer),
                              json={"delivery_address": "TEST shipment-flow", "notes": "TEST"}, timeout=20)
        if place.status_code not in (200, 201):
            pytest.skip(f"Dealer order placement returned {place.status_code} {place.text}")
        order = place.json()
        order_id = order["id"]

        # 3. Create a vehicle & driver
        v = requests.post(f"{API}/distributor/vehicles", headers=_h(tok_dist),
                          json={"plate": "TEST-SH-001", "capacity_tons": 5}, timeout=20).json()
        drv = requests.post(f"{API}/distributor/drivers", headers=_h(tok_dist),
                            json={"name": "TEST_ship_driver"}, timeout=20).json()

        # 4. Assign shipment
        ship = requests.post(f"{API}/distributor/shipments", headers=_h(tok_dist),
                             json={"order_id": order_id, "vehicle_id": v["id"], "driver_id": drv["id"],
                                   "expected_at": "2026-02-01"}, timeout=20)
        assert ship.status_code in (200, 201), ship.text
        assert ship.json()["status"] == "ASSIGNED"

        # 5. Dealer order should be DISPATCHED now
        det = requests.get(f"{API}/dealer/orders/{order_id}", headers=_h(tok_dealer), timeout=20)
        assert det.status_code == 200, det.text
        body = det.json()
        assert body["status"] == "DISPATCHED", f"Expected DISPATCHED got {body['status']}"
        tracking = body.get("tracking", [])
        assert any("DISPATCHED" in (t.get("status") or "") for t in tracking), \
            f"No DISPATCHED tracking entry. Found: {tracking}"


# =============================================================================
# Regional BI
# =============================================================================
class TestRegionalBI:
    REQUIRED = {"dealer_ranking", "fast_movers", "slow_movers",
                "inventory_health_score", "predicted_shortages", "demand_by_region"}

    def test_bi_returns_required_keys(self, tok_dist):
        r = requests.get(f"{API}/distributor/bi", headers=_h(tok_dist), timeout=20)
        assert r.status_code == 200
        data = r.json()
        missing = self.REQUIRED - set(data.keys())
        assert not missing, f"Missing BI keys: {missing}"
        assert isinstance(data["dealer_ranking"], list)
        assert isinstance(data["inventory_health_score"], (int, float))

    def test_dealer_ranking_sorted_desc(self, tok_dist):
        r = requests.get(f"{API}/distributor/bi", headers=_h(tok_dist), timeout=20)
        ranking = r.json()["dealer_ranking"]
        revs = [d["revenue"] for d in ranking]
        assert revs == sorted(revs, reverse=True)


# =============================================================================
# RBAC
# =============================================================================
class TestDistributorRBAC:
    def test_org_admin_can_access_kpis(self, tok_orgadmin):
        r = requests.get(f"{API}/distributor/kpis", headers=_h(tok_orgadmin), timeout=20)
        assert r.status_code == 200

    def test_sales_manager_blocked(self, tok_smgr):
        r = requests.get(f"{API}/distributor/kpis", headers=_h(tok_smgr), timeout=20)
        assert r.status_code == 403

    def test_dealer_blocked(self, tok_dealer):
        r = requests.get(f"{API}/distributor/kpis", headers=_h(tok_dealer), timeout=20)
        assert r.status_code == 403


# =============================================================================
# Iter-8 regression — dealer catalog field names + pricing tier persistence
# =============================================================================
class TestIter8Regression:
    def test_catalog_has_title_mrp_dealerprice_image(self, tok_dealer):
        r = requests.get(f"{API}/dealer/catalog", headers=_h(tok_dealer), timeout=20)
        assert r.status_code == 200, r.text
        rows = r.json()
        assert len(rows) > 0, "Catalog empty"
        for row in rows:
            assert "mrp" in row
            assert "dealer_price" in row
            assert "title" in row and row["title"] and row["title"] != "Tile", \
                f"title fallback used: {row.get('title')!r}"
            assert "image_url" in row
            # GOLD tier => dealer_price = mrp * 0.9
            if row["mrp"] > 0:
                assert abs(row["dealer_price"] - round(row["mrp"] * 0.9, 2)) < 0.05, \
                    f"GOLD discount not applied: mrp={row['mrp']} dealer={row['dealer_price']}"

    def test_dealer_kpis_credit_limit(self, tok_dealer):
        r = requests.get(f"{API}/dealer/kpis", headers=_h(tok_dealer), timeout=20)
        assert r.status_code == 200
        assert r.json().get("credit_limit") == 500000, r.json()

    def test_cart_add_returns_enriched_title(self, tok_dealer):
        cat = requests.get(f"{API}/dealer/catalog", headers=_h(tok_dealer), timeout=20).json()
        assert cat, "Catalog empty"
        prod = cat[0]
        r = requests.post(f"{API}/dealer/cart", headers=_h(tok_dealer),
                          json={"product_id": prod["id"], "qty": 2}, timeout=20)
        assert r.status_code in (200, 201), r.text
        body = r.json()
        lines = body.get("lines", [])
        assert lines, f"Cart returned no lines: {body}"
        matching = [l for l in lines if l.get("product_id") == prod["id"]]
        assert matching
        line = matching[0]
        assert line.get("title") and line["title"] != "Tile", \
            f"Cart line title is fallback: {line}"
