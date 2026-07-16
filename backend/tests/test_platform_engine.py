"""TileSphere Platform Engine — backend tests (iter-12).

Covers public endpoints (plans/roles/hierarchy/quote/leads) and admin
endpoints (RBAC + plan create + lead status update + pricing config).
"""
import os
import uuid

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")


@pytest.fixture(scope="module")
def http():
    # Use plain `requests` module (no shared session) so cookies set during
    # login do not bleed across role-switches in RBAC tests.
    return requests


def _login(email: str, password: str) -> str:
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      headers={"Content-Type": "application/json"},
                      json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture(scope="module")
def super_token():
    return _login("admin@projexino.com", "Admin@123")


@pytest.fixture(scope="module")
def distributor_token():
    return _login("distributor@stonewave.example", "Demo@123")


# -------- Public endpoints (no auth) --------
class TestPublicEndpoints:
    def test_plans(self, http):
        r = http.get(f"{BASE_URL}/api/platform/public/plans")
        assert r.status_code == 200
        data = r.json()
        assert isinstance(data, list)
        codes = {p["code"] for p in data}
        assert {"BASIC", "PREMIUM", "ENTERPRISE"}.issubset(codes)
        for p in data:
            assert "base_price_monthly" in p and p["base_price_monthly"] > 0
            assert "base_price_yearly" in p

    def test_roles_count_29(self, http):
        r = http.get(f"{BASE_URL}/api/platform/public/roles")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 29, f"expected 29 seeded roles, got {len(data)}"

    def test_roles_filter_by_portal(self, http):
        for portal in ("ORGANIZATION", "DISTRIBUTOR", "VENDOR"):
            r = http.get(f"{BASE_URL}/api/platform/public/roles", params={"portal": portal})
            assert r.status_code == 200
            data = r.json()
            assert len(data) > 0
            assert all(x["portal"] == portal for x in data)

    def test_hierarchy_organization(self, http):
        r = http.get(f"{BASE_URL}/api/platform/public/hierarchy", params={"portal": "ORGANIZATION"})
        assert r.status_code == 200
        roots = r.json()
        assert len(roots) == 1
        assert roots[0]["code"] == "ORG_ADMIN"
        assert len(roots[0]["children"]) > 0

    def test_hierarchy_distributor(self, http):
        r = http.get(f"{BASE_URL}/api/platform/public/hierarchy", params={"portal": "DISTRIBUTOR"})
        assert r.status_code == 200
        roots = r.json()
        assert len(roots) >= 1

    def test_hierarchy_vendor(self, http):
        r = http.get(f"{BASE_URL}/api/platform/public/hierarchy", params={"portal": "VENDOR"})
        assert r.status_code == 200
        roots = r.json()
        assert len(roots) >= 1

    def test_quote_basic_monthly(self, http):
        r = http.post(f"{BASE_URL}/api/platform/public/quote", json={
            "plan_code": "BASIC",
            "billing_cycle": "MONTHLY",
            "role_counts": {"SALES_EXECUTIVE": 3},
        })
        assert r.status_code == 200
        data = r.json()
        assert data["currency"] == "INR"
        assert data["total"] == pytest.approx(2827.28, rel=0.01)
        assert data["discount"] == 0
        assert any("Sales" in b["label"] for b in data["breakdown"])

    def test_quote_yearly_discount_applied(self, http):
        r = http.post(f"{BASE_URL}/api/platform/public/quote", json={
            "plan_code": "BASIC",
            "billing_cycle": "YEARLY",
            "role_counts": {"SALES_EXECUTIVE": 3},
        })
        assert r.status_code == 200
        data = r.json()
        assert data["discount"] > 0
        assert any("Yearly discount" in b["label"] for b in data["breakdown"])

    def test_quote_invalid_plan_404(self, http):
        r = http.post(f"{BASE_URL}/api/platform/public/quote", json={
            "plan_code": "NOPE", "billing_cycle": "MONTHLY", "role_counts": {}
        })
        assert r.status_code == 404


@pytest.fixture(scope="module")
def submitted_lead_id(http):
    payload = {
        "plan_code": "BASIC",
        "billing_cycle": "MONTHLY",
        "portal": "ORGANIZATION",
        "role_config": [{"role_code": "SALES_EXECUTIVE", "count": 3}],
        "addons": {"storage_extra_gb": 0},
        "total_price": 2827.28,
        "company_name": f"TEST_Co_{uuid.uuid4().hex[:6]}",
        "contact_name": "QA Bot",
        "email": f"qa_{uuid.uuid4().hex[:6]}@example.com",
        "phone": "9999999999",
        "message": "iter-12 automated test",
    }
    r = http.post(f"{BASE_URL}/api/platform/public/leads", json=payload)
    assert r.status_code == 200, r.text
    return r.json()["lead_id"], payload["email"]


class TestLeads:
    def test_submit_lead_returns_id(self, submitted_lead_id):
        lid, _ = submitted_lead_id
        assert lid

    def test_admin_can_list_lead(self, http, super_token, submitted_lead_id):
        lid, email = submitted_lead_id
        r = http.get(f"{BASE_URL}/api/platform/leads",
                     headers={"Authorization": f"Bearer {super_token}"})
        assert r.status_code == 200
        rows = r.json()
        assert any(row["id"] == lid for row in rows), "submitted lead missing from admin list"

    def test_admin_can_update_lead_status(self, http, super_token, submitted_lead_id):
        lid, _ = submitted_lead_id
        r = http.patch(f"{BASE_URL}/api/platform/leads/{lid}",
                       headers={"Authorization": f"Bearer {super_token}"},
                       json={"status": "CONTACTED"})
        assert r.status_code == 200, r.text
        # GET to verify persistence
        rows = http.get(f"{BASE_URL}/api/platform/leads",
                        headers={"Authorization": f"Bearer {super_token}"}).json()
        row = next(x for x in rows if x["id"] == lid)
        assert row["status"] == "CONTACTED"


# -------- Admin endpoints + RBAC --------
class TestAdminRBAC:
    def test_distributor_cannot_list_plans_admin(self, http, distributor_token):
        r = http.get(f"{BASE_URL}/api/platform/plans",
                     headers={"Authorization": f"Bearer {distributor_token}"})
        assert r.status_code == 403, f"expected 403, got {r.status_code}"

    def test_no_auth_cannot_list_plans_admin(self, http):
        r = http.get(f"{BASE_URL}/api/platform/plans")
        assert r.status_code in (401, 403)

    def test_distributor_cannot_update_pricing(self, http, distributor_token):
        r = http.put(f"{BASE_URL}/api/platform/config/pricing",
                     headers={"Authorization": f"Bearer {distributor_token}"},
                     json={"currency": "INR", "yearly_discount_percent": 17, "tax_percent": 18,
                           "storage_per_extra_gb": 49, "ai_credit_pack_per_1000": 499,
                           "integration_price": 999, "marketplace_addon": 1499})
        assert r.status_code == 403

    def test_super_can_list_plans(self, http, super_token):
        r = http.get(f"{BASE_URL}/api/platform/plans",
                     headers={"Authorization": f"Bearer {super_token}"})
        assert r.status_code == 200
        assert len(r.json()) >= 3


class TestAdminPlanCRUD:
    def test_create_then_list_then_delete_plan(self, http, super_token):
        code = f"TEST_PLAN_{uuid.uuid4().hex[:6].upper()}"
        payload = {
            "code": code, "name": "TEST Plan",
            "tagline": "iter-12 qa",
            "base_price_monthly": 999, "base_price_yearly": 9990,
            "currency": "INR", "storage_gb": 5, "ai_credits": 100,
            "max_users_default": 5, "marketplace_access": False,
            "support_level": "Email", "trial_days": 7,
            "features": ["a", "b"], "highlight": False, "active": True, "sort_order": 99,
        }
        hdr = {"Authorization": f"Bearer {super_token}"}
        r = http.post(f"{BASE_URL}/api/platform/plans", headers=hdr, json=payload)
        assert r.status_code in (200, 201), r.text
        created = r.json()
        rows = http.get(f"{BASE_URL}/api/platform/plans", headers=hdr).json()
        assert any(p["code"] == code for p in rows), "new plan not in list"

        # Cleanup
        rd = http.delete(f"{BASE_URL}/api/platform/plans/{created['id']}", headers=hdr)
        assert rd.status_code in (200, 204)


class TestAdminRoleEngine:
    def test_super_can_list_roles(self, http, super_token):
        r = http.get(f"{BASE_URL}/api/platform/roles",
                     headers={"Authorization": f"Bearer {super_token}"})
        assert r.status_code == 200
        assert len(r.json()) >= 29


class TestPricingConfig:
    def test_super_can_get_pricing(self, http, super_token):
        r = http.get(f"{BASE_URL}/api/platform/config/pricing",
                     headers={"Authorization": f"Bearer {super_token}"})
        assert r.status_code == 200
        data = r.json()
        for k in ("yearly_discount_percent", "tax_percent", "storage_per_extra_gb"):
            assert k in data
