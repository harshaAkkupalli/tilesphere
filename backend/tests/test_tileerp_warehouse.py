"""
TileERP — Warehouse Manager backend test suite (Iter-10)
Covers: auth, KPIs, inventory, bins, GRN (draft+post),
picking (create+complete), packing, dispatch, transfers, audits,
equipment CRUD, barcode scan (INFO + RECEIVE), RBAC + tenant isolation,
and regression: dealer/distributor/sales-manager logins still work.
"""
import os
import time
import pytest
import requests

def _load_backend_url():
    url = os.environ.get("REACT_APP_BACKEND_URL")
    if url:
        return url.rstrip("/")
    try:
        with open("/app/frontend/.env") as f:
            for ln in f:
                if ln.startswith("REACT_APP_BACKEND_URL="):
                    return ln.split("=", 1)[1].strip().rstrip("/")
    except Exception:
        pass
    raise RuntimeError("REACT_APP_BACKEND_URL not set")

BASE = _load_backend_url()
API = f"{BASE}/api"

WH = ("warehouse@stonewave.example", "Demo@123")
DIST = ("distributor@stonewave.example", "Demo@123")
DEALER = ("dealer@morbihub.example", "Demo@123")
SALES = ("sales-manager@stonewave.example", "Demo@123")


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=20)
    assert r.status_code == 200, f"login {email} -> {r.status_code} {r.text}"
    return r.json()


@pytest.fixture(scope="session")
def wh_token():
    return _login(*WH)["token"]


@pytest.fixture(scope="session")
def wh_hdr(wh_token):
    return {"Authorization": f"Bearer {wh_token}", "Content-Type": "application/json"}


@pytest.fixture(scope="session")
def dist_hdr():
    return {"Authorization": f"Bearer {_login(*DIST)['token']}", "Content-Type": "application/json"}


@pytest.fixture(scope="session")
def warehouse_id(wh_hdr):
    r = requests.get(f"{API}/inventory/warehouses", headers=wh_hdr, timeout=20)
    assert r.status_code == 200, r.text
    whs = r.json()
    assert whs, "no warehouses seeded"
    main = next((w for w in whs if w.get("code") == "MAIN"), whs[0])
    return main["id"]


# ====================== Auth + role ======================
class TestAuth:
    def test_warehouse_login_role(self):
        data = _login(*WH)
        assert data["user"]["role"] == "WAREHOUSE_MANAGER"
        assert data["user"]["email"] == WH[0]
        assert isinstance(data["token"], str) and len(data["token"]) > 20


# ====================== KPIs ======================
class TestKpis:
    def test_kpis_returns_all_keys(self, wh_hdr):
        r = requests.get(f"{API}/warehouse/kpis", headers=wh_hdr, timeout=20)
        assert r.status_code == 200, r.text
        d = r.json()
        expected = {
            "grn_pending", "grn_today", "picks_open", "packs_today",
            "dispatches_today", "transfers_open", "stock_value",
            "total_qty", "items_count", "low_stock_count",
            "bins_count", "equipment_active", "equipment_total",
        }
        missing = expected - set(d.keys())
        assert not missing, f"missing KPI keys: {missing}; got {list(d.keys())}"
        assert d["items_count"] >= 12, f"expected >=12 SKUs, got {d['items_count']}"
        assert d["bins_count"] >= 60, f"expected >=60 bins, got {d['bins_count']}"
        assert d["equipment_total"] >= 6
        assert d["equipment_active"] >= 1
        assert d["stock_value"] > 0


# ====================== Inventory ======================
class TestInventory:
    def test_inventory_lists_skus(self, wh_hdr):
        r = requests.get(f"{API}/warehouse/inventory", headers=wh_hdr, timeout=20)
        assert r.status_code == 200, r.text
        rows = r.json()
        assert len(rows) >= 12
        row = rows[0]
        for k in ("item_id", "name", "total_qty"):
            assert k in row, f"missing key {k} in {row.keys()}"


# ====================== Bins ======================
class TestBins:
    def test_list_bins_60(self, wh_hdr):
        r = requests.get(f"{API}/warehouse/bins", headers=wh_hdr, timeout=20)
        assert r.status_code == 200, r.text
        bins = r.json()
        assert len(bins) >= 60
        zones = {b["zone"] for b in bins}
        assert {"A", "B", "C"}.issubset(zones)

    def test_create_bin_zone_d(self, wh_hdr, warehouse_id):
        code = f"D-R01-L1-{int(time.time())}"
        r = requests.post(
            f"{API}/warehouse/bins", headers=wh_hdr,
            json={"warehouse_id": warehouse_id, "code": code, "zone": "D",
                  "rack": "R01", "level": "L1", "capacity": 100},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        assert r.json()["code"] == code
        # verify persisted
        r2 = requests.get(f"{API}/warehouse/bins", headers=wh_hdr, timeout=20)
        codes = [b["code"] for b in r2.json()]
        assert code in codes


# ====================== GRN ======================
class TestGRN:
    def test_create_and_post_grn(self, wh_hdr, warehouse_id):
        # find some inventory items
        inv = requests.get(f"{API}/warehouse/inventory", headers=wh_hdr, timeout=20).json()
        assert inv, "no inventory"
        item_id = inv[0]["item_id"]

        # baseline stock value
        kpis_before = requests.get(f"{API}/warehouse/kpis", headers=wh_hdr, timeout=20).json()
        sv_before = kpis_before["stock_value"]

        payload = {
            "warehouse_id": warehouse_id,
            "vendor_name": "TEST_VendorIter10",
            "received_date": "2026-01-15",
            "notes": "TEST_iter10",
            "lines": [{"item_id": item_id, "qty_received": 5, "unit_cost": 100, "qc_status": "PASS"}],
        }
        r = requests.post(f"{API}/warehouse/grns", headers=wh_hdr, json=payload, timeout=20)
        assert r.status_code == 200, r.text
        grn = r.json()
        assert grn["status"] == "DRAFT"
        assert grn["number"].startswith("GRN-")
        grn_id = grn["id"]

        # GET list -> verify present
        rl = requests.get(f"{API}/warehouse/grns", headers=wh_hdr, timeout=20)
        assert rl.status_code == 200
        assert any(g["id"] == grn_id for g in rl.json())

        # POST
        rp = requests.post(f"{API}/warehouse/grns/{grn_id}/post", headers=wh_hdr, timeout=20)
        assert rp.status_code == 200, rp.text
        assert rp.json().get("ok") is True
        # verify status via list
        rl2 = requests.get(f"{API}/warehouse/grns", headers=wh_hdr, timeout=20).json()
        posted = next(g for g in rl2 if g["id"] == grn_id)
        assert posted["status"] == "POSTED"

        # stock_value should change
        kpis_after = requests.get(f"{API}/warehouse/kpis", headers=wh_hdr, timeout=20).json()
        assert kpis_after["stock_value"] >= sv_before, "stock value should not decrease after GRN post"


# ====================== Pick → Pack → Dispatch ======================
class TestPickPackDispatch:
    @pytest.fixture(scope="class")
    def pick_id(self, wh_hdr, warehouse_id):
        inv = requests.get(f"{API}/warehouse/inventory", headers=wh_hdr, timeout=20).json()
        item = next((i for i in inv if i.get("qty_on_hand", 0) >= 2), inv[0])
        r = requests.post(
            f"{API}/warehouse/picks", headers=wh_hdr,
            json={"warehouse_id": warehouse_id, "order_ref": "TEST_SO_iter10",
                  "customer_name": "TEST_Customer",
                  "lines": [{"item_id": item["item_id"], "qty_required": 2}]},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["number"].startswith("PICK-")
        return d["id"], item["item_id"]

    def test_complete_pick(self, wh_hdr, pick_id):
        pid, item_id = pick_id
        r = requests.post(
            f"{API}/warehouse/picks/{pid}/complete", headers=wh_hdr,
            json={"lines": [{"item_id": item_id, "qty_required": 2, "picked_qty": 2}]},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        assert r.json().get("ok") is True
        # verify pick status via list
        picks = requests.get(f"{API}/warehouse/picks", headers=wh_hdr, timeout=20).json()
        p = next(p for p in picks if p["id"] == pid)
        assert p["status"] == "COMPLETED"

    def test_create_pack(self, wh_hdr, pick_id):
        pid, _ = pick_id
        r = requests.post(
            f"{API}/warehouse/packs", headers=wh_hdr,
            json={"pick_id": pid, "carton_count": 2, "weight_kg": 50},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        pack = r.json()
        assert pack["barcode"].startswith("PK-")
        assert pack["status"] == "PACKED"
        # stash on class via inv hack
        TestPickPackDispatch._pack_id = pack["id"]

    def test_dispatch_pack(self, wh_hdr):
        pack_id = getattr(TestPickPackDispatch, "_pack_id", None)
        assert pack_id, "pack id not created"
        r = requests.post(
            f"{API}/warehouse/dispatches", headers=wh_hdr,
            json={"pack_id": pack_id, "vehicle_no": "MH-12-AB-9999",
                  "driver_name": "TEST_Driver", "destination": "Mumbai"},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["number"].startswith("DISP-")
        # verify pack status flipped
        packs = requests.get(f"{API}/warehouse/packs", headers=wh_hdr, timeout=20).json()
        pk = next((p for p in packs if p["id"] == pack_id), None)
        assert pk and pk["status"] == "DISPATCHED"


# ====================== Transfers ======================
class TestTransfers:
    def test_transfer_same_wh_400(self, wh_hdr, warehouse_id):
        inv = requests.get(f"{API}/warehouse/inventory", headers=wh_hdr, timeout=20).json()
        item_id = inv[0]["item_id"]
        r = requests.post(
            f"{API}/warehouse/transfers", headers=wh_hdr,
            json={"from_warehouse_id": warehouse_id, "to_warehouse_id": warehouse_id,
                  "lines": [{"item_id": item_id, "qty": 1}]},
            timeout=20,
        )
        assert r.status_code == 400

    def test_transfer_list(self, wh_hdr):
        r = requests.get(f"{API}/warehouse/transfers", headers=wh_hdr, timeout=20)
        assert r.status_code == 200


# ====================== Audits ======================
class TestAudits:
    def test_create_audit_with_variance(self, wh_hdr, warehouse_id):
        inv = requests.get(f"{API}/warehouse/inventory", headers=wh_hdr, timeout=20).json()
        # pick 2 items, count = system+1 to create +variance
        lines = []
        for it in inv[:2]:
            lines.append({"item_id": it["item_id"],
                          "system_qty": it.get("qty_on_hand", 0),
                          "counted_qty": it.get("qty_on_hand", 0) + 1})
        r = requests.post(
            f"{API}/warehouse/audits", headers=wh_hdr,
            json={"warehouse_id": warehouse_id, "lines": lines, "notes": "TEST_iter10_audit"},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["number"].startswith("AUD-")


# ====================== Equipment ======================
class TestEquipment:
    def test_list_seed_equipment(self, wh_hdr):
        r = requests.get(f"{API}/warehouse/equipment", headers=wh_hdr, timeout=20)
        assert r.status_code == 200, r.text
        eqs = r.json()
        codes = {e["code"] for e in eqs}
        for c in ("FL-01", "FL-02", "SC-01", "SC-02", "PJ-01", "PJ-02"):
            assert c in codes, f"missing seeded equipment {c}; got {codes}"

    def test_patch_equipment_status(self, wh_hdr):
        eqs = requests.get(f"{API}/warehouse/equipment", headers=wh_hdr, timeout=20).json()
        eq = next((e for e in eqs if e["code"] == "FL-01"), eqs[0])
        prev = eq["status"]
        target = "MAINTENANCE" if prev != "MAINTENANCE" else "ACTIVE"
        r = requests.patch(
            f"{API}/warehouse/equipment/{eq['id']}", headers=wh_hdr,
            json={"status": target}, timeout=20,
        )
        assert r.status_code == 200, r.text
        # verify
        eqs2 = requests.get(f"{API}/warehouse/equipment", headers=wh_hdr, timeout=20).json()
        eq2 = next(e for e in eqs2 if e["id"] == eq["id"])
        assert eq2["status"] == target
        # restore
        requests.patch(f"{API}/warehouse/equipment/{eq['id']}", headers=wh_hdr,
                       json={"status": prev}, timeout=20)

    def test_create_equipment(self, wh_hdr):
        code = f"TEST-{int(time.time())}"
        r = requests.post(
            f"{API}/warehouse/equipment", headers=wh_hdr,
            json={"code": code, "type": "FORKLIFT", "name": "TEST forklift", "status": "ACTIVE"},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        assert r.json()["code"] == code


# ====================== Barcode ======================
class TestBarcode:
    def test_scan_sku_info(self, wh_hdr):
        r = requests.post(
            f"{API}/warehouse/barcode/scan", headers=wh_hdr,
            json={"barcode": "FG-TILE-6060-M", "action": "INFO"},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("resolved", {}).get("kind") in ("item", "sku"), f"got {d}"

    def test_scan_bin_info(self, wh_hdr):
        r = requests.post(
            f"{API}/warehouse/barcode/scan", headers=wh_hdr,
            json={"barcode": "A-R01-L1", "action": "INFO"},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        assert r.json().get("resolved", {}).get("kind") == "bin"

    def test_scan_equipment_info(self, wh_hdr):
        r = requests.post(
            f"{API}/warehouse/barcode/scan", headers=wh_hdr,
            json={"barcode": "FL-01", "action": "INFO"},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        assert r.json().get("resolved", {}).get("kind") == "equipment"

    def test_scan_receive_applies_stock(self, wh_hdr, warehouse_id):
        kpis0 = requests.get(f"{API}/warehouse/kpis", headers=wh_hdr, timeout=20).json()
        qty0 = kpis0["total_qty"]
        r = requests.post(
            f"{API}/warehouse/barcode/scan", headers=wh_hdr,
            json={"barcode": "FG-TILE-6060-M", "action": "RECEIVE",
                  "warehouse_id": warehouse_id, "quantity": 10},
            timeout=20,
        )
        assert r.status_code == 200, r.text
        kpis1 = requests.get(f"{API}/warehouse/kpis", headers=wh_hdr, timeout=20).json()
        assert kpis1["total_qty"] >= qty0 + 10 - 0.001

    def test_recent_scans(self, wh_hdr):
        r = requests.get(f"{API}/warehouse/scans", headers=wh_hdr, timeout=20)
        assert r.status_code == 200
        assert len(r.json()) >= 1


# ====================== RBAC + Tenant isolation ======================
class TestRBAC:
    def test_distributor_blocked_on_warehouse(self, dist_hdr):
        r = requests.get(f"{API}/warehouse/kpis", headers=dist_hdr, timeout=20)
        assert r.status_code == 403, f"expected 403, got {r.status_code} {r.text[:200]}"

    def test_warehouse_blocked_on_distributor(self, wh_hdr):
        r = requests.get(f"{API}/distributor/kpis", headers=wh_hdr, timeout=20)
        assert r.status_code == 403, f"expected 403, got {r.status_code} {r.text[:200]}"

    def test_dealer_blocked_on_warehouse(self):
        tok = _login(*DEALER)["token"]
        hdr = {"Authorization": f"Bearer {tok}"}
        r = requests.get(f"{API}/warehouse/kpis", headers=hdr, timeout=20)
        assert r.status_code == 403


# ====================== Regression: other logins still alive ======================
class TestRegression:
    def test_dealer_login(self):
        d = _login(*DEALER)
        assert d["user"]["role"] == "DEALER"

    def test_distributor_login(self):
        d = _login(*DIST)
        assert d["user"]["role"] == "DISTRIBUTOR"

    def test_sales_manager_login(self):
        d = _login(*SALES)
        assert d["user"]["role"] == "SALES_MANAGER"
