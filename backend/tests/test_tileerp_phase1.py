"""
TileERP Phase 1 backend tests:
- Seeded Stonewave Buyers org with org-admin + procurement-manager + 6 default rules
- TOTP MFA full cycle (setup -> enable -> challenge login -> disable)
- Approval rule listing + role-gating
- Purchase Requisition: single-level (auto routed to PM) and multi-level (PM -> ORG_ADMIN)
- Notifications (created on submit, mark-read, read-all)
- Audit log
- PO + acknowledge + GRN flow with multi-tenant vendor side
- Approval rule CRUD
- MFA login challenge negative cases
- Tenant isolation: vendor sees only their POs
"""
import os
import time
import uuid
import pytest
import pyotp
import requests

BASE_URL = (
    os.environ.get("REACT_APP_BACKEND_URL")
    or open("/app/frontend/.env").read().split("REACT_APP_BACKEND_URL=")[1].split("\n")[0]
).rstrip("/")
API = f"{BASE_URL}/api"

ORG_ADMIN_EMAIL = "org-admin@stonewave.example"
ORG_ADMIN_PASSWORD = "Demo@123"
PM_EMAIL = "procurement@stonewave.example"
PM_PASSWORD = "Demo@123"
VENDOR_EMAIL = "demo-vendor@ceranexus.com"
VENDOR_PASSWORD = "Demo@123"

state = {}


def _bearer(t):
    return {"Authorization": f"Bearer {t}"}


def _bj(t):
    return {"Authorization": f"Bearer {t}", "Content-Type": "application/json"}


def _login(email, password):
    return requests.post(f"{API}/auth/login", json={"email": email, "password": password})


# =====================================================================
# 1. Seeded accounts + tenant
# =====================================================================
class TestSeededAccounts:
    def test_org_admin_login(self):
        r = _login(ORG_ADMIN_EMAIL, ORG_ADMIN_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        # If MFA leaked from a previous run, fail clearly
        assert "token" in d, f"login returned no token (MFA possibly left enabled): {d}"
        assert d["user"]["role"] == "ORG_ADMIN"
        assert d["user"]["account_status"] == "APPROVED"
        assert "Stonewave Buyers" in d["tenant"]["name"]
        assert d["tenant"]["slug"] == "stonewave-buyers"
        state["org_admin_token"] = d["token"]
        state["org_admin_id"] = d["user"]["id"]
        state["stonewave_tenant_id"] = d["tenant"]["id"]

    def test_pm_login(self):
        r = _login(PM_EMAIL, PM_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["role"] == "PROCUREMENT_MANAGER"
        assert d["user"]["account_status"] == "APPROVED"
        assert d["tenant"]["id"] == state["stonewave_tenant_id"]
        state["pm_token"] = d["token"]
        state["pm_id"] = d["user"]["id"]

    def test_vendor_login(self):
        r = _login(VENDOR_EMAIL, VENDOR_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["user"]["role"] == "VENDOR_ADMIN"
        state["vendor_token"] = d["token"]
        state["vendor_tenant_id"] = d["tenant"]["id"]


# =====================================================================
# 2. Approval rules: 6 seeded + role-gated read
# =====================================================================
class TestApprovalRulesSeed:
    def test_org_admin_sees_six_rules(self):
        r = requests.get(f"{API}/approvals/rules", headers=_bearer(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        rules = r.json()
        assert len(rules) >= 6, f"Expected >=6 seeded rules, got {len(rules)}: {rules}"
        for rule in rules:
            assert rule["tenant_id"] == state["stonewave_tenant_id"]
            assert "levels" in rule and len(rule["levels"]) >= 1

    def test_pm_cannot_read_rules(self):
        r = requests.get(f"{API}/approvals/rules", headers=_bearer(state["pm_token"]))
        assert r.status_code == 403, r.text


# =====================================================================
# 3. Purchase Requisition: small total (single-level -> PM only)
# =====================================================================
class TestPRSingleLevel:
    def test_pm_creates_small_pr(self):
        payload = {
            "title": f"TEST_PR_small_{uuid.uuid4().hex[:6]}",
            "department": "Operations",
            "lines": [
                {"item_name": "Office chairs", "quantity": 5, "unit": "pcs", "estimated_price": 4000},
            ],  # total = 20,000
        }
        r = requests.post(f"{API}/procurement/requisitions", json=payload,
                          headers=_bj(state["pm_token"]))
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["status"] == "DRAFT"
        assert d["estimated_total"] == 20000
        state["pr_small_id"] = d["id"]

    def test_pm_submits_small_pr(self):
        pr_id = state["pr_small_id"]
        r = requests.post(f"{API}/procurement/requisitions/{pr_id}/submit",
                          headers=_bj(state["pm_token"]))
        assert r.status_code == 200, r.text
        d = r.json()
        # single-level rule (PM only) -> PENDING_APPROVAL with total_levels=1
        assert d["status"] in ("PENDING_APPROVAL", "APPROVED"), d
        st = d["approval_state"]
        assert st["total_levels"] == 1
        assert st["steps"][0]["approver_role"] == "PROCUREMENT_MANAGER"

    def test_pm_approves_small_pr(self):
        pr_id = state["pr_small_id"]
        # If already APPROVED via AUTO, skip
        r_get = requests.get(f"{API}/procurement/requisitions/{pr_id}",
                             headers=_bearer(state["pm_token"]))
        assert r_get.status_code == 200
        if r_get.json()["status"] == "APPROVED":
            return
        r = requests.post(
            f"{API}/approvals/purchase_requisition/{pr_id}/action",
            json={"action": "APPROVE"},
            headers=_bj(state["pm_token"]),
        )
        assert r.status_code == 200, r.text
        # Verify state
        r2 = requests.get(f"{API}/procurement/requisitions/{pr_id}",
                          headers=_bearer(state["pm_token"]))
        assert r2.status_code == 200
        assert r2.json()["status"] == "APPROVED"


# =====================================================================
# 4. Purchase Requisition: large total (multi-level: PM -> ORG_ADMIN)
# =====================================================================
class TestPRMultiLevel:
    def test_org_admin_creates_large_pr(self):
        payload = {
            "title": f"TEST_PR_large_{uuid.uuid4().hex[:6]}",
            "department": "IT",
            "lines": [
                {"item_name": "Server rack", "quantity": 1, "unit": "pcs", "estimated_price": 80000},
            ],  # total = 80,000  > 50k
        }
        r = requests.post(f"{API}/procurement/requisitions", json=payload,
                          headers=_bj(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["estimated_total"] == 80000
        state["pr_large_id"] = d["id"]

    def test_submit_large_pr_creates_two_levels(self):
        pr_id = state["pr_large_id"]
        r = requests.post(f"{API}/procurement/requisitions/{pr_id}/submit",
                          headers=_bj(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        st = r.json()["approval_state"]
        assert st["total_levels"] == 2, st
        assert st["steps"][0]["approver_role"] == "PROCUREMENT_MANAGER"
        assert st["steps"][1]["approver_role"] == "ORG_ADMIN"
        assert r.json()["status"] == "PENDING_APPROVAL"

    def test_pm_sees_pending_approval(self):
        r = requests.get(f"{API}/approvals/pending", headers=_bearer(state["pm_token"]))
        assert r.status_code == 200
        pending = r.json()
        ids = [p["id"] for p in pending]
        assert state["pr_large_id"] in ids, f"PM should see large PR pending: got {ids}"

    def test_org_admin_cannot_act_at_level1(self):
        # Cross-role attempt: ORG_ADMIN approves a PM-step
        r = requests.post(
            f"{API}/approvals/purchase_requisition/{state['pr_large_id']}/action",
            json={"action": "APPROVE"},
            headers=_bj(state["org_admin_token"]),
        )
        assert r.status_code == 403, r.text
        assert "PROCUREMENT_MANAGER" in r.json().get("detail", "")

    def test_pm_approves_level1(self):
        r = requests.post(
            f"{API}/approvals/purchase_requisition/{state['pr_large_id']}/action",
            json={"action": "APPROVE", "comment": "ok from PM"},
            headers=_bj(state["pm_token"]),
        )
        assert r.status_code == 200, r.text
        st = r.json()
        # State now advanced to level 2
        # The endpoint returns approval state directly
        assert st.get("current_level") == 2 or st.get("status") == "PENDING_APPROVAL"

    def test_org_admin_approves_level2_final(self):
        r = requests.post(
            f"{API}/approvals/purchase_requisition/{state['pr_large_id']}/action",
            json={"action": "APPROVE", "comment": "final"},
            headers=_bj(state["org_admin_token"]),
        )
        assert r.status_code == 200, r.text
        # Verify final status APPROVED
        r2 = requests.get(f"{API}/procurement/requisitions/{state['pr_large_id']}",
                          headers=_bearer(state["org_admin_token"]))
        assert r2.json()["status"] == "APPROVED"


# =====================================================================
# 5. Notifications
# =====================================================================
class TestNotifications:
    def test_pm_received_approval_notification(self):
        r = requests.get(f"{API}/notifications", headers=_bearer(state["pm_token"]))
        assert r.status_code == 200, r.text
        d = r.json()
        assert "items" in d and "unread_count" in d
        approval_items = [i for i in d["items"] if i.get("kind") == "approval"]
        assert len(approval_items) >= 1, "PM should have at least one approval notification"
        state["pm_notif_id"] = approval_items[0]["id"]

    def test_mark_single_read(self):
        nid = state["pm_notif_id"]
        before = requests.get(f"{API}/notifications", headers=_bearer(state["pm_token"])).json()
        before_unread = before["unread_count"]
        r = requests.post(f"{API}/notifications/{nid}/read", headers=_bearer(state["pm_token"]))
        assert r.status_code == 200, r.text
        after = requests.get(f"{API}/notifications", headers=_bearer(state["pm_token"])).json()
        # unread count should drop by at least 1 (if it was unread)
        assert after["unread_count"] <= before_unread

    def test_mark_all_read(self):
        r = requests.post(f"{API}/notifications/read-all", headers=_bearer(state["pm_token"]))
        assert r.status_code == 200, r.text
        d = requests.get(f"{API}/notifications", headers=_bearer(state["pm_token"])).json()
        assert d["unread_count"] == 0


# =====================================================================
# 6. Audit log
# =====================================================================
class TestAudit:
    def test_audit_tenant_scoped(self):
        r = requests.get(f"{API}/audit", headers=_bearer(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        items = r.json()
        assert isinstance(items, list)
        assert len(items) > 0
        actions = {i["action"] for i in items}
        # Confirm at least PR + approval actions were captured
        expected_subset = {"pr.create", "pr.submit", "approval.approve"}
        assert expected_subset.issubset(actions), f"missing audit actions: {expected_subset - actions}"
        # Field-shape checks
        for it in items[:5]:
            assert "actor_email" in it
            assert "action" in it
            assert "entity_type" in it
            assert "entity_id" in it
            assert "created_at" in it


# =====================================================================
# 7. PO + acknowledge + GRN
# =====================================================================
class TestPOAndGRN:
    def test_lookup_claymont_tenant_id(self):
        r = requests.get(f"{API}/marketplace/vendors", headers=_bearer(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        vendors = r.json()
        claymont = next((v for v in vendors if v.get("slug") == "claymont-ceramics"), None)
        assert claymont is not None, f"Claymont vendor missing: {vendors}"
        state["claymont_tenant_id"] = claymont["id"]

    def test_org_admin_creates_po(self):
        payload = {
            "vendor_tenant_id": state["claymont_tenant_id"],
            "title": f"TEST_PO_{uuid.uuid4().hex[:6]}",
            "lines": [
                {"item_name": "Glossy Ivory 80x80", "quantity": 10, "unit": "box", "unit_price": 2500},
            ],  # total = 25,000  -> single-level via PM
        }
        r = requests.post(f"{API}/procurement/purchase-orders", json=payload,
                          headers=_bj(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["status"] == "DRAFT"
        assert d["total"] == 25000
        state["po_id"] = d["id"]

    def test_submit_po(self):
        r = requests.post(f"{API}/procurement/purchase-orders/{state['po_id']}/submit",
                          headers=_bj(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        st = r.json()["approval_state"]
        # PO must route to PM (single level)
        assert st["total_levels"] >= 1
        assert st["steps"][0]["approver_role"] == "PROCUREMENT_MANAGER"

    def test_pm_approves_po(self):
        r = requests.post(
            f"{API}/approvals/purchase_order/{state['po_id']}/action",
            json={"action": "APPROVE"},
            headers=_bj(state["pm_token"]),
        )
        assert r.status_code == 200, r.text
        r2 = requests.get(f"{API}/procurement/purchase-orders/{state['po_id']}",
                          headers=_bearer(state["org_admin_token"]))
        assert r2.json()["status"] == "APPROVED"

    def test_vendor_sees_po(self):
        r = requests.get(f"{API}/procurement/purchase-orders", headers=_bearer(state["vendor_token"]))
        assert r.status_code == 200, r.text
        ids = [p["id"] for p in r.json()]
        assert state["po_id"] in ids, "Vendor should see APPROVED PO"

    def test_vendor_acknowledges_po(self):
        r = requests.post(f"{API}/procurement/purchase-orders/{state['po_id']}/acknowledge",
                          headers=_bj(state["vendor_token"]))
        assert r.status_code == 200, r.text
        r2 = requests.get(f"{API}/procurement/purchase-orders/{state['po_id']}",
                          headers=_bearer(state["org_admin_token"]))
        assert r2.json()["status"] == "ACKNOWLEDGED"

    def test_grn_fulfills_po(self):
        payload = {
            "purchase_order_id": state["po_id"],
            "lines": [
                {"po_line_index": 0, "item_name": "Glossy Ivory 80x80",
                 "received_quantity": 10, "accepted_quantity": 10},
            ],
        }
        r = requests.post(f"{API}/procurement/grn", json=payload,
                          headers=_bj(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        # PO should now be FULFILLED
        r2 = requests.get(f"{API}/procurement/purchase-orders/{state['po_id']}",
                          headers=_bearer(state["org_admin_token"]))
        assert r2.json()["status"] == "FULFILLED"


# =====================================================================
# 8. Tenant isolation: vendor cannot see buyer-side PRs / GRNs
# =====================================================================
class TestTenantIsolation:
    def test_vendor_cannot_see_stonewave_prs(self):
        r = requests.get(f"{API}/procurement/requisitions", headers=_bearer(state["vendor_token"]))
        assert r.status_code == 200
        # Vendor has tenant_id = claymont; should not see PRs from stonewave tenant
        items = r.json()
        assert all(p["tenant_id"] != state["stonewave_tenant_id"] for p in items)

    def test_vendor_pos_only_their_vendor_side(self):
        r = requests.get(f"{API}/procurement/purchase-orders", headers=_bearer(state["vendor_token"]))
        assert r.status_code == 200
        for p in r.json():
            assert p["vendor_tenant_id"] == state["vendor_tenant_id"]


# =====================================================================
# 9. Approval rule CRUD (+ audit)
# =====================================================================
class TestApprovalRuleCRUD:
    def test_create_rule(self):
        payload = {
            "name": f"TEST_rule_{uuid.uuid4().hex[:6]}",
            "entity_type": "purchase_requisition",
            "min_value": 0,
            "max_value": 1000,
            "levels": [{"level": 1, "approver_role": "PROCUREMENT_MANAGER"}],
        }
        r = requests.post(f"{API}/approvals/rules", json=payload,
                          headers=_bj(state["org_admin_token"]))
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["tenant_id"] == state["stonewave_tenant_id"]
        state["new_rule_id"] = d["id"]

    def test_delete_rule(self):
        rule_id = state["new_rule_id"]
        r = requests.delete(f"{API}/approvals/rules/{rule_id}",
                            headers=_bj(state["org_admin_token"]))
        assert r.status_code == 200, r.text

    def test_audit_has_rule_create_and_delete(self):
        r = requests.get(f"{API}/audit?entity_type=approval_rule",
                         headers=_bearer(state["org_admin_token"]))
        assert r.status_code == 200
        actions = {i["action"] for i in r.json()}
        assert "approval_rule.create" in actions
        assert "approval_rule.delete" in actions


# =====================================================================
# 10. MFA full cycle  +  negative cases  (run LAST and always cleanup)
# =====================================================================
@pytest.fixture(scope="class")
def ensure_mfa_disabled():
    """Always make sure org-admin MFA is OFF when these tests finish, even on failure."""
    yield
    # Best-effort cleanup via direct DB access
    try:
        import asyncio
        from motor.motor_asyncio import AsyncIOMotorClient
        async def _clean():
            c = AsyncIOMotorClient(os.environ.get("MONGO_URL"))
            db = c[os.environ.get("DB_NAME")]
            await db.users.update_one(
                {"email": ORG_ADMIN_EMAIL},
                {"$set": {"mfa_enabled": False},
                 "$unset": {"mfa_secret": "", "mfa_pending_secret": ""}},
            )
        try:
            loop = asyncio.get_event_loop()
            if loop.is_closed():
                raise RuntimeError("closed")
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
        loop.run_until_complete(_clean())
    except Exception as e:
        print(f"[WARN] could not reset MFA via mongo: {e}")


@pytest.mark.usefixtures("ensure_mfa_disabled")
class TestMFAFullCycle:
    def test_setup_returns_secret(self):
        # Re-login fresh to avoid stale token issues
        r = _login(ORG_ADMIN_EMAIL, ORG_ADMIN_PASSWORD)
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        state["mfa_token_pre"] = token

        r2 = requests.post(f"{API}/auth/mfa/setup", headers=_bearer(token))
        assert r2.status_code == 200, r2.text
        d = r2.json()
        assert "secret" in d and "otpauth_uri" in d
        state["mfa_secret"] = d["secret"]

    def test_enable_with_valid_code(self):
        totp = pyotp.TOTP(state["mfa_secret"])
        code = totp.now()
        r = requests.post(f"{API}/auth/mfa/enable", json={"code": code},
                          headers=_bj(state["mfa_token_pre"]))
        assert r.status_code == 200, r.text
        assert r.json()["mfa_enabled"] is True

    def test_login_now_requires_mfa(self):
        r = _login(ORG_ADMIN_EMAIL, ORG_ADMIN_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("requires_mfa") is True, f"expected requires_mfa: {d}"
        assert d.get("mfa_token"), "expected mfa_token"
        assert "token" not in d or not d.get("token"), "should NOT return access token at this stage"
        state["mfa_login_token"] = d["mfa_token"]

    def test_mfa_login_wrong_code_401(self):
        r = requests.post(f"{API}/auth/mfa/login",
                          json={"mfa_token": state["mfa_login_token"], "code": "000000"})
        assert r.status_code == 401, r.text

    def test_mfa_login_invalid_token_401(self):
        r = requests.post(f"{API}/auth/mfa/login",
                          json={"mfa_token": "this.is.not.jwt", "code": "123456"})
        assert r.status_code == 401, r.text

    def test_mfa_login_succeeds_with_fresh_code(self):
        # Wait a moment to avoid reusing the same TOTP window if test_enable_with_valid_code
        # consumed the current window
        time.sleep(1)
        code = pyotp.TOTP(state["mfa_secret"]).now()
        r = requests.post(f"{API}/auth/mfa/login",
                          json={"mfa_token": state["mfa_login_token"], "code": code})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("token"), "expected access token after MFA challenge"
        assert d["user"]["email"] == ORG_ADMIN_EMAIL
        state["mfa_authed_token"] = d["token"]

    def test_disable_mfa(self):
        time.sleep(1)
        code = pyotp.TOTP(state["mfa_secret"]).now()
        r = requests.post(f"{API}/auth/mfa/disable", json={"code": code},
                          headers=_bj(state["mfa_authed_token"]))
        assert r.status_code == 200, r.text
        assert r.json()["mfa_enabled"] is False

    def test_login_no_longer_requires_mfa(self):
        r = _login(ORG_ADMIN_EMAIL, ORG_ADMIN_PASSWORD)
        assert r.status_code == 200, r.text
        d = r.json()
        assert not d.get("requires_mfa"), f"MFA must be disabled by end of suite: {d}"
        assert d.get("token"), "login must return access token directly when MFA off"
