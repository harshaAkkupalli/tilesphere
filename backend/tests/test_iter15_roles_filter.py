"""Iteration 15 — Bug fix verification: /api/roles must filter by plan for ORG_ADMIN.

The Org Admin's "Roles & Permissions" page was leaking platform-only roles
(SUPER_ADMIN, BUYER, VENDOR_*, DEALER_*, DISTRIBUTOR_*). The fix limits the
list to plan-included roles + ORG_ADMIN. SUPER_ADMIN must still see all
17 builtin roles for the platform admin portal.
"""

import os
import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    open("/app/frontend/.env").read().strip().split("=", 1)[1] if False else None,
)
if not BASE_URL:
    # fall back to reading frontend/.env directly
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip()
                break
BASE_URL = BASE_URL.rstrip("/")

ORG_ADMIN_EMAIL = "org-admin@stonewave.example"
ORG_ADMIN_PASSWORD = "Demo@123"
SUPER_ADMIN_EMAIL = "admin@projexino.com"
SUPER_ADMIN_PASSWORD = "Admin@123"

PLATFORM_ONLY_PREFIXES = ("SUPER_ADMIN", "BUYER", "VENDOR_", "DEALER_", "DISTRIBUTOR_")

EXPECTED_ENTERPRISE_ROLES = {
    "ORG_ADMIN", "PURCHASE_MANAGER", "STORE_MANAGER",
    "WAREHOUSE_MANAGER", "DISPATCH_MANAGER",
    "PRODUCTION_MANAGER", "FINANCE_MANAGER",
    "SALES_MARKETING_MANAGER",
}


# --- fixtures ---

@pytest.fixture(scope="module")
def org_admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_PASSWORD},
                      timeout=10)
    assert r.status_code == 200, f"org admin login failed: {r.status_code} {r.text}"
    return r.json()["token"]


@pytest.fixture(scope="module")
def super_admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": SUPER_ADMIN_EMAIL, "password": SUPER_ADMIN_PASSWORD},
                      timeout=10)
    assert r.status_code == 200, f"super admin login failed: {r.status_code} {r.text}"
    return r.json()["token"]


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


# --- tests ---

class TestRolesFiltering:
    """Org Admin's GET /api/roles is filtered to plan-included roles."""

    def test_org_admin_roles_no_platform_only_roles(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/roles", headers=_auth(org_admin_token), timeout=10)
        assert r.status_code == 200
        roles = r.json()
        assert isinstance(roles, list) and len(roles) > 0
        leaked = [x["name"] for x in roles
                  if x["name"].startswith(PLATFORM_ONLY_PREFIXES)]
        assert leaked == [], f"Platform-only roles leaked to ORG_ADMIN: {leaked}"

    def test_org_admin_roles_include_expected_plan_roles(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/roles", headers=_auth(org_admin_token), timeout=10)
        assert r.status_code == 200
        names = {x["name"] for x in r.json()}
        missing = EXPECTED_ENTERPRISE_ROLES - names
        assert not missing, f"Expected enterprise-plan roles missing from /api/roles: {missing}. Got: {sorted(names)}"

    def test_org_admin_roles_match_effective_plan(self, org_admin_token):
        plan_r = requests.get(f"{BASE_URL}/api/org/effective-plan",
                              headers=_auth(org_admin_token), timeout=10)
        assert plan_r.status_code == 200
        plan = plan_r.json()
        assert plan["plan_code"] == "ENTERPRISE"
        plan_role_codes = {r["code"] for r in plan["enabled_roles"]}
        # Should have 23 enabled roles (regression from iter-14)
        assert len(plan_role_codes) == 23, f"expected 23 enabled roles, got {len(plan_role_codes)}"

        roles_r = requests.get(f"{BASE_URL}/api/roles", headers=_auth(org_admin_token), timeout=10)
        roles_names = {x["name"] for x in roles_r.json() if x["is_system"]}
        # System roles surfaced for org admin should be a subset of plan_role_codes ∪ {ORG_ADMIN}
        allowed = plan_role_codes | {"ORG_ADMIN"}
        extra = roles_names - allowed
        assert not extra, f"Org admin sees system roles outside of plan: {extra}"


class TestSuperAdminRolesRegression:
    """Super Admin still sees every builtin role."""

    def test_super_admin_sees_all_builtin_roles(self, super_admin_token):
        r = requests.get(f"{BASE_URL}/api/roles", headers=_auth(super_admin_token), timeout=10)
        assert r.status_code == 200
        roles = r.json()
        system_names = [x["name"] for x in roles if x["is_system"]]
        # builtin roles include SUPER_ADMIN, BUYER, VENDOR_ADMIN, etc.
        for required in ("SUPER_ADMIN", "BUYER", "VENDOR_ADMIN", "ORG_ADMIN"):
            assert required in system_names, f"SUPER_ADMIN portal missing builtin role {required}"
        # Sanity — at least 17 system entries (the original builtin set)
        assert len(system_names) >= 17, f"SUPER_ADMIN got only {len(system_names)} system roles"


class TestCustomRoleLifecycle:
    """Custom roles still creatable + deletable by ORG_ADMIN and show in listing."""

    def test_create_list_delete_custom_role(self, org_admin_token):
        # Create
        create_r = requests.post(
            f"{BASE_URL}/api/roles",
            headers={**_auth(org_admin_token), "Content-Type": "application/json"},
            json={"name": "TEST_LEAD", "description": "test lead role",
                  "parent_role": "ORG_ADMIN", "permissions": []},
            timeout=10,
        )
        assert create_r.status_code in (200, 201), f"create failed: {create_r.status_code} {create_r.text}"
        new_role = create_r.json()
        role_id = new_role.get("id")
        assert role_id, f"no id in response: {new_role}"
        # POST response may not include is_system; verified via list below.
        assert new_role["name"] == "TEST_LEAD"

        # List - should show custom role
        list_r = requests.get(f"{BASE_URL}/api/roles", headers=_auth(org_admin_token), timeout=10)
        assert list_r.status_code == 200
        found = [x for x in list_r.json() if x["name"] == "TEST_LEAD"]
        assert found, "TEST_LEAD not found after creation"
        assert found[0]["is_system"] is False

        # Delete (cleanup)
        del_r = requests.delete(f"{BASE_URL}/api/roles/{role_id}",
                                headers=_auth(org_admin_token), timeout=10)
        assert del_r.status_code in (200, 204), f"delete failed: {del_r.status_code} {del_r.text}"

        # Verify gone
        list2 = requests.get(f"{BASE_URL}/api/roles", headers=_auth(org_admin_token), timeout=10)
        names_after = [x["name"] for x in list2.json()]
        assert "TEST_LEAD" not in names_after, "TEST_LEAD still present after delete"


class TestRegressions:
    """Quick regressions from iter-14."""

    def test_effective_plan_enterprise_23_roles(self, org_admin_token):
        r = requests.get(f"{BASE_URL}/api/org/effective-plan",
                         headers=_auth(org_admin_token), timeout=10)
        assert r.status_code == 200
        plan = r.json()
        assert plan["plan_code"] == "ENTERPRISE"
        assert len(plan["enabled_roles"]) == 23

    def test_user_creation_invalid_role_blocked(self, org_admin_token):
        # Attempting to assign a platform-only role should not be allowed.
        r = requests.post(
            f"{BASE_URL}/api/org/users",
            headers={**_auth(org_admin_token), "Content-Type": "application/json"},
            json={"email": "TEST_blocked@stonewave.example", "name": "Blocked",
                  "role": "SUPER_ADMIN", "password": "Demo@123"},
            timeout=10,
        )
        assert r.status_code in (400, 402, 403, 422), \
            f"Org admin should not be able to create SUPER_ADMIN seat: {r.status_code} {r.text}"
