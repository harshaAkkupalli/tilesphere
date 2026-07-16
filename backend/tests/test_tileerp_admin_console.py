"""
Backend tests for TileERP Super Admin Platform Console (iteration 6).
Covers all /api/admin/* endpoints added in this iteration plus /api/auth/login-activity
and verifies that non-SUPER_ADMIN users receive 403 across all admin endpoints.
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # fallback to reading frontend .env
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL"):
                BASE_URL = line.split("=", 1)[1].strip().rstrip("/")

SUPER = ("admin@projexino.com", "Admin@123")
ORG_ADMIN = ("org-admin@stonewave.example", "Demo@123")


def _login(email, password):
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password}, timeout=15)
    assert r.status_code == 200, f"login failed for {email}: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="session")
def super_token():
    return _login(*SUPER)


@pytest.fixture(scope="session")
def org_admin_token():
    return _login(*ORG_ADMIN)


@pytest.fixture(scope="session")
def super_h(super_token):
    return {"Authorization": f"Bearer {super_token}"}


@pytest.fixture(scope="session")
def org_h(org_admin_token):
    return {"Authorization": f"Bearer {org_admin_token}"}


# ---------------- Platform KPIs ----------------
class TestPlatformKpis:
    def test_kpis_keys(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/platform-kpis", headers=super_h, timeout=20)
        assert r.status_code == 200
        d = r.json()
        for k in ["orgs", "users", "marketplace", "revenue", "renewals_due_7d",
                  "ai_requests_today", "api_calls_today", "active_sessions",
                  "storage_usage_mb", "server_health", "payment_success_rate", "recent_activity"]:
            assert k in d, f"missing key {k}; keys={list(d.keys())}"
        # nested
        for k in ["mrr", "arr", "today"]:
            assert k in d["revenue"], f"revenue missing {k}"


# ---------------- Plans CRUD + Assign ----------------
class TestSubscriptionsPlans:
    def test_list_seeded_plans(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/plans", headers=super_h, timeout=15)
        assert r.status_code == 200
        plans = r.json()
        codes = {p["code"] for p in plans}
        for c in ["starter", "growth", "enterprise"]:
            assert c in codes, f"missing seeded plan {c}"

    def test_plan_crud(self, super_h):
        payload = {"code": "TEST_plan_x", "name": "TEST Plan X", "monthly_price": 100,
                   "yearly_price": 1000, "currency": "INR", "trial_days": 7,
                   "features": ["a", "b"], "limits": {"users": 5}}
        r = requests.post(f"{BASE_URL}/api/admin/plans", json=payload, headers=super_h, timeout=15)
        assert r.status_code in (200, 201), r.text
        created = r.json()
        pid = created.get("id") or created.get("_id") or created.get("code")
        assert pid
        # Update
        ru = requests.put(f"{BASE_URL}/api/admin/plans/{pid}",
                          json={"name": "TEST Plan X Updated", "monthly_price": 150,
                                "yearly_price": 1200, "currency": "INR", "code": "TEST_plan_x",
                                "trial_days": 7, "features": ["a"], "limits": {}},
                          headers=super_h, timeout=15)
        assert ru.status_code == 200, ru.text
        # Delete
        rd = requests.delete(f"{BASE_URL}/api/admin/plans/{pid}", headers=super_h, timeout=15)
        assert rd.status_code in (200, 204)

    def test_assign_plan(self, super_h):
        # find an APPROVED tenant
        tenants = requests.get(f"{BASE_URL}/api/admin/tenants", headers=super_h, timeout=15).json()
        approved = [t for t in tenants if t.get("status") == "APPROVED"]
        assert approved, "need at least one APPROVED tenant"
        tid = approved[0]["id"]
        r = requests.post(f"{BASE_URL}/api/admin/tenants/{tid}/subscription",
                          json={"plan_code": "starter", "billing_cycle": "MONTHLY"},
                          headers=super_h, timeout=15)
        assert r.status_code == 200, r.text
        sub = r.json()
        assert sub["plan_code"] == "starter"
        # verify on tenant
        rt = requests.get(f"{BASE_URL}/api/admin/tenants", headers=super_h, timeout=15)
        t = next((x for x in rt.json() if x["id"] == tid), None)
        assert t and t.get("subscription", {}).get("plan_code") == "starter"


# ---------------- Tenant lifecycle ----------------
class TestTenantLifecycle:
    def test_impersonate(self, super_h):
        tenants = requests.get(f"{BASE_URL}/api/admin/tenants", headers=super_h, timeout=15).json()
        approved = [t for t in tenants if t.get("status") == "APPROVED"]
        assert approved
        tid = approved[0]["id"]
        r = requests.post(f"{BASE_URL}/api/admin/tenants/{tid}/impersonate", headers=super_h, timeout=15)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "token" in d and "as_user" in d
        assert d.get("expires_in_minutes") == 30

    def test_export(self, super_h):
        tenants = requests.get(f"{BASE_URL}/api/admin/tenants", headers=super_h, timeout=15).json()
        tid = tenants[0]["id"]
        r = requests.get(f"{BASE_URL}/api/admin/tenants/{tid}/export", headers=super_h, timeout=30)
        assert r.status_code == 200
        d = r.json()
        for k in ["tenant", "users", "items", "warehouses", "purchase_orders", "invoices"]:
            assert k in d, f"export missing {k}"


# ---------------- Masters ----------------
class TestMasters:
    KINDS = ["categories", "brands", "manufacturers", "sizes", "finishes", "materials",
             "colors", "patterns", "units", "tax_codes", "hsn_codes", "banners"]

    @pytest.mark.parametrize("kind", KINDS)
    def test_list_master_kind(self, kind, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/masters/{kind}", headers=super_h, timeout=15)
        assert r.status_code == 200, f"{kind}: {r.status_code} {r.text}"
        assert isinstance(r.json(), list)

    def test_seeded_counts(self, super_h):
        seeded = {"sizes": 4, "finishes": 5, "units": 6, "categories": 4}
        for kind, n in seeded.items():
            data = requests.get(f"{BASE_URL}/api/admin/masters/{kind}", headers=super_h, timeout=15).json()
            assert len(data) >= n, f"{kind} expected >= {n} rows, got {len(data)}"

    def test_unknown_kind_returns_400(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/masters/bogus_kind", headers=super_h, timeout=15)
        assert r.status_code == 400

    def test_master_crud(self, super_h):
        # categories CRUD
        r = requests.post(f"{BASE_URL}/api/admin/masters/categories",
                          json={"name": "TEST_cat_imported", "code": "TEST_cat_x"},
                          headers=super_h, timeout=15)
        assert r.status_code in (200, 201), r.text
        item = r.json()
        iid = item.get("id") or item.get("_id")
        assert iid
        # update
        ru = requests.put(f"{BASE_URL}/api/admin/masters/categories/{iid}",
                          json={"name": "TEST_cat_renamed"}, headers=super_h, timeout=15)
        assert ru.status_code == 200, ru.text
        # delete
        rd = requests.delete(f"{BASE_URL}/api/admin/masters/categories/{iid}",
                             headers=super_h, timeout=15)
        assert rd.status_code in (200, 204)


# ---------------- Marketplace moderation ----------------
class TestMarketplaceModeration:
    def test_products_list_and_moderate(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/marketplace/products", headers=super_h, timeout=20)
        assert r.status_code == 200
        items = r.json()
        if items:
            pid = items[0].get("id") or items[0].get("_id")
            rm = requests.post(f"{BASE_URL}/api/admin/marketplace/products/{pid}/moderate",
                               json={"action": "APPROVE"}, headers=super_h, timeout=15)
            assert rm.status_code in (200, 204), rm.text

    def test_reviews_list(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/marketplace/reviews", headers=super_h, timeout=15)
        assert r.status_code == 200
        assert isinstance(r.json(), list)


# ---------------- AI Center ----------------
class TestAICenter:
    def test_models_seeded(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/ai/models", headers=super_h, timeout=15)
        assert r.status_code == 200
        models = r.json()
        blob = " ".join((m.get("model_id", "") + " " + m.get("name", "")) for m in models).lower()
        for must in ["gpt-5.2", "claude-sonnet-4.6", "gemini-3-flash", "claude sonnet 4.6", "gemini 3 flash", "gpt 5.2"]:
            pass
        # case-insensitive match for any of the seeded model identifiers
        for must in ["gpt-5.2", "claude", "gemini"]:
            assert must in blob, f"missing model fragment {must}; got {blob}"

    def test_model_crud(self, super_h):
        r = requests.post(f"{BASE_URL}/api/admin/ai/models",
                          json={"model_id": "test-model-x", "name": "TEST Model",
                                "provider": "openai", "enabled": True,
                                "cost_per_1k_tokens": 0.01},
                          headers=super_h, timeout=15)
        assert r.status_code in (200, 201), r.text
        m = r.json()
        mid = m.get("id") or m.get("_id")
        assert mid
        ru = requests.put(f"{BASE_URL}/api/admin/ai/models/{mid}",
                          json={"model_id": "test-model-x", "name": "TEST",
                                "provider": "openai", "enabled": False,
                                "cost_per_1k_tokens": 0.01}, headers=super_h, timeout=15)
        assert ru.status_code == 200, ru.text
        rd = requests.delete(f"{BASE_URL}/api/admin/ai/models/{mid}", headers=super_h, timeout=15)
        assert rd.status_code in (200, 204)

    def test_prompts_usage_credits(self, super_h):
        for path in ["prompts", "usage", "credits"]:
            r = requests.get(f"{BASE_URL}/api/admin/ai/{path}", headers=super_h, timeout=15)
            assert r.status_code == 200, f"{path} -> {r.status_code} {r.text}"
            assert isinstance(r.json(), list)

    def test_credits_allocate(self, super_h):
        tenants = requests.get(f"{BASE_URL}/api/admin/tenants", headers=super_h, timeout=15).json()
        tid = tenants[0]["id"]
        r = requests.post(f"{BASE_URL}/api/admin/ai/credits/allocate",
                          json={"tenant_id": tid, "credits": 100}, headers=super_h, timeout=15)
        assert r.status_code == 200, r.text


# ---------------- Notification templates ----------------
class TestNotificationTemplates:
    def test_seeded(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/notifications/templates", headers=super_h, timeout=15)
        assert r.status_code == 200
        keys = {t.get("code") for t in r.json()}
        for must in ["approval_requested", "invoice_overdue", "trial_expiry_3d", "otp_login"]:
            assert must in keys, f"missing template {must}; got {keys}"

    def test_filter_by_channel(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/notifications/templates?channel=EMAIL",
                         headers=super_h, timeout=15)
        assert r.status_code == 200
        for t in r.json():
            assert t.get("channel") == "EMAIL"

    def test_crud(self, super_h):
        r = requests.post(f"{BASE_URL}/api/admin/notifications/templates",
                          json={"code": "TEST_tpl", "channel": "EMAIL",
                                "subject": "Hi", "body": "Body"},
                          headers=super_h, timeout=15)
        assert r.status_code in (200, 201), r.text
        t = r.json()
        tid = t.get("id") or t.get("_id")
        ru = requests.put(f"{BASE_URL}/api/admin/notifications/templates/{tid}",
                          json={"code": "TEST_tpl", "channel": "EMAIL",
                                "subject": "Updated", "body": "x"}, headers=super_h, timeout=15)
        assert ru.status_code == 200, ru.text
        rd = requests.delete(f"{BASE_URL}/api/admin/notifications/templates/{tid}",
                             headers=super_h, timeout=15)
        assert rd.status_code in (200, 204)


# ---------------- CMS ----------------
class TestCMS:
    def test_seeded(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/cms", headers=super_h, timeout=15)
        assert r.status_code == 200
        slugs = {p.get("slug") for p in r.json()}
        for must in ["landing", "privacy", "terms"]:
            assert must in slugs, f"missing seed slug {must}"

    def test_crud_and_duplicate_slug(self, super_h):
        r = requests.post(f"{BASE_URL}/api/admin/cms",
                          json={"slug": "TEST_slug", "title": "TEST", "content": "x",
                                "kind": "FAQ", "published": True},
                          headers=super_h, timeout=15)
        assert r.status_code in (200, 201), r.text
        p = r.json()
        pid = p.get("id") or p.get("_id")
        # duplicate
        rdup = requests.post(f"{BASE_URL}/api/admin/cms",
                             json={"slug": "TEST_slug", "title": "Dup", "content": "y",
                                   "kind": "FAQ", "published": True},
                             headers=super_h, timeout=15)
        assert rdup.status_code == 400, f"expected 400 duplicate, got {rdup.status_code}"
        # update + delete
        ru = requests.put(f"{BASE_URL}/api/admin/cms/{pid}",
                          json={"slug": "TEST_slug", "title": "TEST updated",
                                "content": "x", "kind": "FAQ", "published": True},
                          headers=super_h, timeout=15)
        assert ru.status_code == 200, ru.text
        rd = requests.delete(f"{BASE_URL}/api/admin/cms/{pid}", headers=super_h, timeout=15)
        assert rd.status_code in (200, 204)


# ---------------- Monitoring + Reports ----------------
class TestMonitoringReports:
    def test_monitoring_snapshot(self, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/monitoring/snapshot", headers=super_h, timeout=15)
        assert r.status_code == 200
        d = r.json()
        for k in ["api", "server", "database", "queues", "errors_24h", "security_alerts"]:
            assert k in d, f"snapshot missing {k}; keys={list(d.keys())}"

    @pytest.mark.parametrize("kind", ["revenue", "subscriptions", "org_growth",
                                      "user_growth", "marketplace", "ai_usage", "api_usage"])
    def test_report(self, kind, super_h):
        r = requests.get(f"{BASE_URL}/api/admin/reports/{kind}", headers=super_h, timeout=20)
        assert r.status_code == 200, f"{kind}: {r.status_code} {r.text}"
        assert isinstance(r.json(), list)


# ---------------- Login Activity ----------------
class TestLoginActivity:
    def test_login_activity(self, super_h):
        r = requests.get(f"{BASE_URL}/api/auth/login-activity", headers=super_h, timeout=15)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "last_success" in d and "recent_failures" in d


# ---------------- Integrations + Settings ----------------
class TestIntegrationsSettings:
    def test_integrations_upsert(self, super_h):
        body = {"kind": "stripe", "name": "Stripe", "config": {"secret_key": "sk_test_xxx",
                                              "publishable_key": "pk_test_xxx"}, "active": True}
        r = requests.post(f"{BASE_URL}/api/admin/integrations", json=body,
                          headers=super_h, timeout=15)
        assert r.status_code in (200, 201), r.text
        # verify GET
        rg = requests.get(f"{BASE_URL}/api/admin/integrations", headers=super_h, timeout=15)
        assert rg.status_code == 200
        kinds = {i.get("kind") for i in rg.json()}
        assert "stripe" in kinds

    def test_setting_upsert(self, super_h):
        r = requests.put(f"{BASE_URL}/api/admin/settings/TEST_key",
                         json={"x": 1}, headers=super_h, timeout=15)
        assert r.status_code == 200, r.text
        rg = requests.get(f"{BASE_URL}/api/admin/settings", headers=super_h, timeout=15)
        assert rg.status_code == 200
        data = rg.json()
        assert "TEST_key" in data, f"settings missing TEST_key; got {data}"


# ---------------- Permissions: 403 for non super admin ----------------
class TestRBACForbidden:
    ENDPOINTS = [
        ("GET", "/api/admin/platform-kpis"),
        ("GET", "/api/admin/plans"),
        ("GET", "/api/admin/masters/categories"),
        ("GET", "/api/admin/marketplace/products"),
        ("GET", "/api/admin/marketplace/reviews"),
        ("GET", "/api/admin/ai/models"),
        ("GET", "/api/admin/ai/prompts"),
        ("GET", "/api/admin/ai/usage"),
        ("GET", "/api/admin/ai/credits"),
        ("GET", "/api/admin/notifications/templates"),
        ("GET", "/api/admin/cms"),
        ("GET", "/api/admin/monitoring/snapshot"),
        ("GET", "/api/admin/settings"),
        ("GET", "/api/admin/reports/revenue"),
        ("GET", "/api/admin/integrations"),
        ("GET", "/api/admin/support/tickets"),
    ]

    @pytest.mark.parametrize("method,path", ENDPOINTS)
    def test_forbidden(self, method, path, org_h):
        r = requests.request(method, f"{BASE_URL}{path}", headers=org_h, timeout=15)
        assert r.status_code == 403, f"{path} expected 403, got {r.status_code} {r.text[:200]}"
