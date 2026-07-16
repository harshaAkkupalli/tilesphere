"""TileERP Dealer Portal end-to-end backend tests (iter 8).

Covers: auth/RBAC, catalog, cart, wishlist, quotes, orders, Stripe checkout,
loyalty, returns, profile, repeat/cancel, regression of iter-7 approval fix.

Run: pytest /app/backend/tests/test_tileerp_dealer.py -v \
        --junitxml=/app/test_reports/pytest/iter8_dealer.xml
"""

import os
import time
import pytest
import requests

def _read_backend_url():
    u = os.environ.get("REACT_APP_BACKEND_URL")
    if u:
        return u.rstrip("/")
    try:
        with open("/app/frontend/.env") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    return line.split("=", 1)[1].strip().rstrip("/")
    except Exception:
        pass
    return ""


BASE_URL = _read_backend_url()
assert BASE_URL, "REACT_APP_BACKEND_URL is required"

DEALER = ("dealer@morbihub.example", "Demo@123")
ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")
SALES_MGR = ("sales-manager@stonewave.example", "Demo@123")
PROCUREMENT = ("procurement@stonewave.example", "Demo@123")


# --------- helpers ---------
def _login(creds):
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": creds[0], "password": creds[1]}, timeout=20)
    assert r.status_code == 200, f"Login failed for {creds[0]}: {r.status_code} {r.text}"
    return r.json()["token"]


def _h(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def dealer_token():
    return _login(DEALER)


@pytest.fixture(scope="module")
def org_admin_token():
    return _login(ORG_ADMIN)


@pytest.fixture(scope="module")
def sales_mgr_token():
    return _login(SALES_MGR)


@pytest.fixture(scope="module")
def procurement_token():
    return _login(PROCUREMENT)


# ============================================================
# 1. Auth & basic identity
# ============================================================
class TestDealerAuth:
    def test_dealer_login(self):
        r = requests.post(f"{BASE_URL}/api/auth/login",
                          json={"email": DEALER[0], "password": DEALER[1]}, timeout=20)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "token" in body
        u = body["user"]
        assert u["role"] == "DEALER"
        assert u.get("account_status") == "APPROVED"
        assert u.get("dealer_id")

    def test_dealer_profile(self, dealer_token):
        r = requests.get(f"{BASE_URL}/api/dealer/profile", headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "user" in data and "dealer" in data
        assert data["dealer"].get("code") == "DLR-001"
        assert data["dealer"].get("pricing_tier") == "GOLD"


# ============================================================
# 2. KPIs
# ============================================================
class TestDealerKPIs:
    def test_kpis_shape(self, dealer_token):
        r = requests.get(f"{BASE_URL}/api/dealer/kpis", headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200, r.text
        k = r.json()
        for key in ["total_orders", "pending_orders", "in_transit", "delivered",
                    "outstanding_balance", "available_credit", "credit_limit",
                    "loyalty_points", "cart_items"]:
            assert key in k, f"missing key {key} in KPIs"
        assert k["credit_limit"] == 500000
        # available_credit = credit_limit - outstanding (could be 500000 or less)
        assert k["available_credit"] == k["credit_limit"] - k["outstanding_balance"]


# ============================================================
# 3. Catalog
# ============================================================
class TestDealerCatalog:
    def test_catalog_returns_dealer_pricing(self, dealer_token):
        r = requests.get(f"{BASE_URL}/api/dealer/catalog", headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200, r.text
        items = r.json()
        assert isinstance(items, list)
        if items:
            it = items[0]
            assert "mrp" in it and "dealer_price" in it
            # GOLD = 10% off
            assert round(it["mrp"] * 0.90, 2) == it["dealer_price"]

    def test_catalog_search_case_insensitive(self, dealer_token):
        # just smoke — should not error even if no match
        r = requests.get(f"{BASE_URL}/api/dealer/catalog?search=GLOSSY",
                         headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200, r.text


# ============================================================
# 4. Cart (depends on catalog having at least 1 product)
# ============================================================
@pytest.fixture(scope="module")
def catalog_products(dealer_token):
    r = requests.get(f"{BASE_URL}/api/dealer/catalog", headers=_h(dealer_token), timeout=20)
    return r.json() if r.status_code == 200 else []


@pytest.fixture(scope="module")
def sample_product_id(catalog_products):
    if not catalog_products:
        pytest.skip("No catalog products seeded — cart/order tests skipped")
    return catalog_products[0]["id"]


class TestDealerCart:
    def test_cart_add_update_remove(self, dealer_token, sample_product_id):
        # cleanup
        requests.delete(f"{BASE_URL}/api/dealer/cart/{sample_product_id}",
                        headers=_h(dealer_token), timeout=20)
        # add qty 2
        r = requests.post(f"{BASE_URL}/api/dealer/cart",
                          json={"product_id": sample_product_id, "qty": 2},
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201), r.text
        # get → enriched + subtotal
        r = requests.get(f"{BASE_URL}/api/dealer/cart", headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200
        body = r.json()
        assert "lines" in body and "total" in body
        line = next((l for l in body["lines"] if l["product_id"] == sample_product_id), None)
        assert line is not None
        assert line["qty"] == 2
        assert "title" in line and "unit_price" in line and "subtotal" in line
        # qty 0 removes
        r = requests.post(f"{BASE_URL}/api/dealer/cart",
                          json={"product_id": sample_product_id, "qty": 0},
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201)
        r = requests.get(f"{BASE_URL}/api/dealer/cart", headers=_h(dealer_token), timeout=20)
        line = next((l for l in r.json()["lines"] if l["product_id"] == sample_product_id), None)
        assert line is None

    def test_cart_isolation_other_user_cannot_see(self, dealer_token, org_admin_token):
        # org-admin is not a dealer → 403
        r = requests.get(f"{BASE_URL}/api/dealer/cart", headers=_h(org_admin_token), timeout=20)
        assert r.status_code == 403


# ============================================================
# 5. Wishlist
# ============================================================
class TestDealerWishlist:
    def test_wishlist_add_dup_delete(self, dealer_token, sample_product_id):
        # add
        r = requests.post(f"{BASE_URL}/api/dealer/wishlist",
                          json={"product_id": sample_product_id},
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201), r.text
        # dup → ok with duplicate flag
        r = requests.post(f"{BASE_URL}/api/dealer/wishlist",
                          json={"product_id": sample_product_id},
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201)
        body = r.json()
        assert body.get("ok") is True
        assert body.get("duplicate") is True
        # get
        r = requests.get(f"{BASE_URL}/api/dealer/wishlist", headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200
        wl = r.json()
        assert any(w.get("product_id") == sample_product_id for w in wl)
        # has enriched product info
        match = next(w for w in wl if w["product_id"] == sample_product_id)
        assert "title" in match or "product" in match
        # delete
        r = requests.delete(f"{BASE_URL}/api/dealer/wishlist/{sample_product_id}",
                            headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 204)


# ============================================================
# 6. Quote requests
# ============================================================
class TestDealerQuotes:
    def test_create_and_list_quote(self, dealer_token, sample_product_id):
        r = requests.post(f"{BASE_URL}/api/dealer/quote-requests",
                          json={"lines": [{"product_id": sample_product_id, "qty": 5}],
                                "remarks": "TEST_quote"},
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201), r.text
        body = r.json()
        assert body.get("status") in ("PENDING", "OPEN", "DRAFT")
        # GET
        r = requests.get(f"{BASE_URL}/api/dealer/quote-requests",
                         headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200
        items = r.json()
        assert isinstance(items, list)
        # find ours
        ours = [i for i in items if i.get("remarks") == "TEST_quote"]
        assert ours, "quote request not returned"
        # enriched lines
        line = ours[0]["lines"][0]
        assert "title" in line or "product_title" in line
        assert "list_price" in line or "unit_price" in line


# ============================================================
# 7. Orders (place / get / repeat / cancel)
# ============================================================
@pytest.fixture(scope="module")
def placed_order(dealer_token, sample_product_id):
    # Clear cart, add 2 items, place order
    requests.delete(f"{BASE_URL}/api/dealer/cart/{sample_product_id}",
                    headers=_h(dealer_token), timeout=20)
    requests.post(f"{BASE_URL}/api/dealer/cart",
                  json={"product_id": sample_product_id, "qty": 3},
                  headers=_h(dealer_token), timeout=20)
    r = requests.post(f"{BASE_URL}/api/dealer/orders",
                      json={"delivery_address": "TEST_addr Mumbai 400001",
                            "use_loyalty_points": 0},
                      headers=_h(dealer_token), timeout=30)
    assert r.status_code in (200, 201), r.text
    return r.json()


class TestDealerOrders:
    def test_order_created_state(self, placed_order):
        o = placed_order
        assert o.get("status") == "PENDING_PAYMENT"
        assert o.get("payment_status") == "UNPAID"
        assert o.get("total", 0) > 0
        # earn = floor(total * 0.02)
        import math
        assert o.get("earn_points") == math.floor(o["total"] * 0.02)

    def test_cart_emptied_after_order(self, dealer_token, placed_order):
        r = requests.get(f"{BASE_URL}/api/dealer/cart", headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200
        assert r.json().get("lines") == []

    def test_list_and_get_order_with_tracking(self, dealer_token, placed_order):
        r = requests.get(f"{BASE_URL}/api/dealer/orders", headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200
        assert any(o["id"] == placed_order["id"] for o in r.json())
        r = requests.get(f"{BASE_URL}/api/dealer/orders/{placed_order['id']}",
                         headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "tracking" in d
        assert isinstance(d["tracking"], list)

    def test_repeat_order_repopulates_cart(self, dealer_token, placed_order):
        # ensure empty
        r = requests.get(f"{BASE_URL}/api/dealer/cart", headers=_h(dealer_token), timeout=20)
        for l in r.json().get("lines", []):
            requests.delete(f"{BASE_URL}/api/dealer/cart/{l['product_id']}",
                            headers=_h(dealer_token), timeout=20)
        r = requests.post(f"{BASE_URL}/api/dealer/orders/{placed_order['id']}/repeat",
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201), r.text
        r = requests.get(f"{BASE_URL}/api/dealer/cart", headers=_h(dealer_token), timeout=20)
        assert len(r.json().get("lines", [])) > 0
        # cleanup cart
        for l in r.json().get("lines", []):
            requests.delete(f"{BASE_URL}/api/dealer/cart/{l['product_id']}",
                            headers=_h(dealer_token), timeout=20)

    def test_cancel_pending_order(self, dealer_token, placed_order):
        r = requests.post(f"{BASE_URL}/api/dealer/orders/{placed_order['id']}/cancel",
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201), r.text


# ============================================================
# 8. Stripe checkout (session creation only — do NOT pay)
# ============================================================
class TestStripeCheckout:
    @pytest.fixture(scope="class")
    def fresh_order(self, dealer_token, sample_product_id):
        requests.post(f"{BASE_URL}/api/dealer/cart",
                      json={"product_id": sample_product_id, "qty": 1},
                      headers=_h(dealer_token), timeout=20)
        r = requests.post(f"{BASE_URL}/api/dealer/orders",
                          json={"delivery_address": "TEST_stripe Mumbai",
                                "use_loyalty_points": 0},
                          headers=_h(dealer_token), timeout=30)
        assert r.status_code in (200, 201)
        return r.json()

    def test_checkout_session_created(self, dealer_token, fresh_order):
        r = requests.post(f"{BASE_URL}/api/dealer/checkout/session",
                          json={"order_id": fresh_order["id"],
                                "origin_url": "https://example.com"},
                          headers=_h(dealer_token), timeout=40)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "url" in body and "session_id" in body
        assert "stripe.com" in body["url"]
        # status endpoint should NOT mark paid
        time.sleep(1)
        r2 = requests.get(f"{BASE_URL}/api/dealer/checkout/status/{body['session_id']}",
                          headers=_h(dealer_token), timeout=20)
        assert r2.status_code == 200, r2.text
        st = r2.json()
        # in test mode session is open/unpaid
        assert st.get("payment_status") in ("unpaid", "no_payment_required", "open", None) or \
               st.get("status") in ("open", "complete")
        # order should still be UNPAID
        r3 = requests.get(f"{BASE_URL}/api/dealer/orders/{fresh_order['id']}",
                          headers=_h(dealer_token), timeout=20)
        assert r3.status_code == 200
        assert r3.json().get("payment_status") in ("UNPAID", "unpaid")

    def test_webhook_endpoint_responds(self):
        # smoke — endpoint exists and returns 2xx/4xx (not 404/500)
        r = requests.post(f"{BASE_URL}/api/webhook/stripe",
                          data="{}",
                          headers={"Content-Type": "application/json"},
                          timeout=20)
        assert r.status_code in (200, 400, 401, 422), r.text


# ============================================================
# 9. Loyalty
# ============================================================
class TestLoyalty:
    def test_loyalty_shape(self, dealer_token):
        r = requests.get(f"{BASE_URL}/api/dealer/loyalty",
                         headers=_h(dealer_token), timeout=20)
        assert r.status_code == 200, r.text
        body = r.json()
        assert "account" in body and "ledger" in body
        acc = body["account"]
        assert "balance" in acc and "lifetime_earned" in acc and "lifetime_redeemed" in acc

    def test_redeem_zero_when_balance_zero(self, dealer_token, sample_product_id):
        # if balance is 0, asking to redeem must not blow up and cap to 0
        # add cart
        requests.post(f"{BASE_URL}/api/dealer/cart",
                      json={"product_id": sample_product_id, "qty": 1},
                      headers=_h(dealer_token), timeout=20)
        r = requests.post(f"{BASE_URL}/api/dealer/orders",
                          json={"delivery_address": "TEST_redeem",
                                "use_loyalty_points": 9999},
                          headers=_h(dealer_token), timeout=30)
        # Either 200 with redeemed=0 OR 400 reject
        assert r.status_code in (200, 201, 400), r.text
        if r.status_code in (200, 201):
            body = r.json()
            # redeem must be capped to balance (0)
            assert body.get("redeemed_points", 0) == 0 or body.get("loyalty_redeemed", 0) == 0
            # cleanup — cancel
            requests.post(f"{BASE_URL}/api/dealer/orders/{body['id']}/cancel",
                          headers=_h(dealer_token), timeout=20)


# ============================================================
# 10. Returns
# ============================================================
class TestReturns:
    def test_create_and_list_return(self, dealer_token, placed_order):
        # placed_order was cancelled — but the endpoint accepts any order_id;
        # if the backend rejects non-DELIVERED, that's also acceptable
        r = requests.post(f"{BASE_URL}/api/dealer/returns",
                          json={"order_id": placed_order["id"],
                                "reason": "TEST_damaged_tiles"},
                          headers=_h(dealer_token), timeout=20)
        assert r.status_code in (200, 201, 400), r.text
        r2 = requests.get(f"{BASE_URL}/api/dealer/returns",
                          headers=_h(dealer_token), timeout=20)
        assert r2.status_code == 200


# ============================================================
# 11. RBAC — non-dealer roles must get 403
# ============================================================
class TestRBAC:
    @pytest.mark.parametrize("path", [
        "/api/dealer/kpis",
        "/api/dealer/catalog",
        "/api/dealer/cart",
        "/api/dealer/orders",
        "/api/dealer/loyalty",
        "/api/dealer/profile",
    ])
    def test_org_admin_blocked(self, org_admin_token, path):
        r = requests.get(f"{BASE_URL}{path}", headers=_h(org_admin_token), timeout=20)
        assert r.status_code == 403, f"{path}: {r.status_code}"

    @pytest.mark.parametrize("path", ["/api/dealer/cart", "/api/dealer/orders", "/api/dealer/loyalty"])
    def test_sales_mgr_blocked(self, sales_mgr_token, path):
        r = requests.get(f"{BASE_URL}{path}", headers=_h(sales_mgr_token), timeout=20)
        assert r.status_code == 403

    @pytest.mark.parametrize("path", ["/api/dealer/cart", "/api/dealer/orders", "/api/dealer/profile"])
    def test_procurement_blocked(self, procurement_token, path):
        r = requests.get(f"{BASE_URL}{path}", headers=_h(procurement_token), timeout=20)
        assert r.status_code == 403


# ============================================================
# 12. Iter-7 regression — ApprovalAction.note fix
# ============================================================
class TestIter7Regression:
    def test_decide_expense_does_not_500(self, sales_mgr_token):
        # we don't have a known expense id from clean state — but the contract
        # is: a missing id returns 404, NOT a 500 due to body.note.
        r = requests.post(f"{BASE_URL}/api/sales/expenses/does-not-exist/decide",
                          json={"action": "APPROVE"},
                          headers=_h(sales_mgr_token), timeout=20)
        assert r.status_code != 500, f"500 regression: {r.text}"

    def test_decide_leave_does_not_500(self, sales_mgr_token):
        r = requests.post(f"{BASE_URL}/api/sales/leaves/does-not-exist/decide",
                          json={"action": "APPROVE"},
                          headers=_h(sales_mgr_token), timeout=20)
        assert r.status_code != 500, f"500 regression: {r.text}"
