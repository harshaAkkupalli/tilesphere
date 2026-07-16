"""
TileERP Sales Manager / Sales Executive — iteration 7 backend tests
Covers /api/sales/* endpoints (leads, customers, dealers, quotations, orders,
visits, targets, team, collections, tasks, expenses, leaves, kpis) and RBAC.
"""
import os
import pytest
import requests
from datetime import datetime

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

CREDS = {
    "sm":   ("sales-manager@stonewave.example", "Demo@123"),
    "se1":  ("sales-exec1@stonewave.example",   "Demo@123"),
    "se2":  ("sales-exec2@stonewave.example",   "Demo@123"),
    "oa":   ("org-admin@stonewave.example",     "Demo@123"),
    "proc": ("procurement@stonewave.example",   "Demo@123"),
}

_token_cache = {}


def _login(role):
    if role in _token_cache:
        return _token_cache[role]
    email, pw = CREDS[role]
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=20)
    assert r.status_code == 200, f"login {email}: {r.status_code} {r.text}"
    data = r.json()
    user = data.get("user") or {}
    assert user.get("account_status") == "APPROVED", f"account_status not APPROVED: {data}"
    assert data.get("token"), "no token"
    _token_cache[role] = (data["token"], user)
    return _token_cache[role]


def H(role):
    tok, _ = _login(role)
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


# ---------------- Login / KPIs ----------------
class TestLoginAndKPIs:
    def test_sales_manager_login(self):
        tok, user = _login("sm")
        assert user.get("role") == "SALES_MANAGER"

    def test_sales_exec_login(self):
        tok, user = _login("se1")
        assert user.get("role") == "SALES_EXECUTIVE"

    def test_kpis_shape(self):
        r = requests.get(f"{API}/sales/kpis", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        kpis = r.json()
        expected = {"sales_today","sales_month","pending_quotations","awaiting_approval",
                    "confirmed_orders","pending_orders","leads_assigned","new_leads_today",
                    "followups_due_today","collection_pending","dealer_orders",
                    "customer_visits","target_achievement_pct","target_value"}
        missing = expected - set(kpis.keys())
        assert not missing, f"KPI keys missing: {missing}; got={list(kpis.keys())}"


# ---------------- Leads ----------------
class TestLeads:
    def test_manager_sees_seeded_leads(self):
        r = requests.get(f"{API}/sales/leads", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        leads = r.json()
        names = {l.get("name") for l in leads}
        seeded = {"Anil Khanna","Geeta Sharma","Builders Edge","Maya Patel","Studio Lumen"}
        assert seeded.issubset(names), f"expected seeded leads, got {names}"

    def test_exec_only_sees_own_leads(self):
        tok, user = _login("se1")
        uid = user["id"]
        r = requests.get(f"{API}/sales/leads", headers=H("se1"), timeout=20)
        assert r.status_code == 200, r.text
        leads = r.json()
        assert len(leads) > 0, "exec should see at least their own assigned leads"
        for l in leads:
            assert l.get("assigned_to") == uid, f"exec saw lead not assigned to them: {l}"

    def test_create_lead_auto_assign(self):
        tok, user = _login("sm")
        body = {"name": "TEST_Lead_AutoAssign", "company": "TEST_Acme",
                "estimated_value": 12000, "phone": "9999999999"}
        r = requests.post(f"{API}/sales/leads", headers=H("sm"), json=body, timeout=20)
        assert r.status_code == 200, r.text
        lead = r.json()
        assert lead["name"] == "TEST_Lead_AutoAssign"
        assert lead["assigned_to"] == user["id"], "creator auto-assigned"
        assert lead["stage"] == "NEW"

    def test_update_lead_stage_and_note(self):
        tok, _ = _login("sm")
        c = requests.post(f"{API}/sales/leads", headers=H("sm"),
                          json={"name": "TEST_Lead_Stage"}, timeout=20).json()
        r = requests.put(f"{API}/sales/leads/{c['id']}", headers=H("sm"),
                         json={"stage": "QUALIFIED", "notes_add": "test note"}, timeout=20)
        assert r.status_code == 200, r.text
        upd = r.json()
        assert upd["stage"] == "QUALIFIED"
        assert any(n.get("text") == "test note" for n in upd.get("notes", []))


# ---------------- Customers ----------------
class TestCustomers:
    def test_list_and_kinds(self):
        r = requests.get(f"{API}/sales/customers", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        items = r.json()
        kinds = {c.get("kind") for c in items}
        for k in ("BUILDER", "ARCHITECT", "DESIGNER", "CONTRACTOR", "CUSTOMER"):
            assert k in kinds, f"missing kind {k}; got {kinds}"

    def test_filter_builder(self):
        r = requests.get(f"{API}/sales/customers?kind=BUILDER", headers=H("sm"), timeout=20)
        assert r.status_code == 200
        for c in r.json():
            assert c.get("kind") == "BUILDER"

    def test_create_customer(self):
        body = {"name": "TEST_Customer_X", "kind": "CUSTOMER", "phone": "8888888888"}
        r = requests.post(f"{API}/sales/customers", headers=H("sm"), json=body, timeout=20)
        assert r.status_code == 200, r.text
        assert r.json()["name"] == "TEST_Customer_X"


# ---------------- Dealers ----------------
class TestDealers:
    def test_seeded_dealers(self):
        r = requests.get(f"{API}/sales/dealers", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        names = {d.get("name") for d in r.json()}
        assert {"Morbi Tile Hub", "Pune Tile Center"}.issubset(names), names

    def test_create_dealer(self):
        body = {"name": "TEST_Dealer_X", "city": "Surat"}
        r = requests.post(f"{API}/sales/dealers", headers=H("sm"), json=body, timeout=20)
        assert r.status_code == 200, r.text


# ---------------- Quotations ----------------
class TestQuotations:
    @pytest.fixture(scope="class")
    def customer_id(self):
        r = requests.get(f"{API}/sales/customers", headers=H("sm"), timeout=20)
        return r.json()[0]["id"]

    def test_create_quote_total(self, customer_id):
        body = {"customer_id": customer_id, "lines": [
            {"product": "Glossy 600x600", "qty": 10, "unit": "box",
             "unit_price": 850, "discount_pct": 0},
            {"product": "Matte 300x300", "qty": 5, "unit": "box",
             "unit_price": 400, "discount_pct": 10},
        ]}
        r = requests.post(f"{API}/sales/quotations", headers=H("sm"), json=body, timeout=20)
        assert r.status_code == 200, r.text
        q = r.json()
        assert q["status"] == "DRAFT"
        expected = round(10*850 + 5*400*0.9, 2)
        assert abs(q.get("total", 0) - expected) < 0.5, f"expected total {expected}, got {q.get('total')}"

    def test_send_then_approve_perm(self, customer_id):
        body = {"customer_id": customer_id, "lines": [
            {"product": "X", "qty": 1, "unit": "box", "unit_price": 100, "discount_pct": 0}]}
        q = requests.post(f"{API}/sales/quotations", headers=H("sm"), json=body, timeout=20).json()
        r = requests.post(f"{API}/sales/quotations/{q['id']}/transition?status=SENT",
                          headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        # Sales Exec should be forbidden from approving
        r2 = requests.post(f"{API}/sales/quotations/{q['id']}/transition?status=APPROVED",
                           headers=H("se1"), timeout=20)
        assert r2.status_code in (403, 404), f"exec approve should be blocked: {r2.status_code} {r2.text}"
        # Manager can approve
        r3 = requests.post(f"{API}/sales/quotations/{q['id']}/transition?status=APPROVED",
                           headers=H("sm"), timeout=20)
        assert r3.status_code == 200, r3.text

    def test_duplicate(self, customer_id):
        body = {"customer_id": customer_id, "lines": [
            {"product": "Y", "qty": 2, "unit": "box", "unit_price": 50, "discount_pct": 0}]}
        q = requests.post(f"{API}/sales/quotations", headers=H("sm"), json=body, timeout=20).json()
        r = requests.post(f"{API}/sales/quotations/{q['id']}/duplicate", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        dup = r.json()
        assert dup["status"] == "DRAFT"
        assert dup.get("number") != q.get("number"), "duplicate should get a fresh number"

    def test_convert_to_order_requires_approved(self, customer_id):
        body = {"customer_id": customer_id, "lines": [
            {"product": "Z", "qty": 1, "unit": "box", "unit_price": 100, "discount_pct": 0}]}
        q = requests.post(f"{API}/sales/quotations", headers=H("sm"), json=body, timeout=20).json()
        r = requests.post(f"{API}/sales/quotations/{q['id']}/convert-to-order",
                          headers=H("sm"), timeout=20)
        assert r.status_code in (400, 409), f"non-approved should reject: {r.status_code}"
        # approve and retry
        requests.post(f"{API}/sales/quotations/{q['id']}/transition?status=SENT", headers=H("sm"), timeout=20)
        requests.post(f"{API}/sales/quotations/{q['id']}/transition?status=APPROVED", headers=H("sm"), timeout=20)
        r2 = requests.post(f"{API}/sales/quotations/{q['id']}/convert-to-order",
                           headers=H("sm"), timeout=20)
        assert r2.status_code == 200, r2.text


# ---------------- Orders ----------------
class TestOrders:
    @pytest.fixture(scope="class")
    def customer_id(self):
        return requests.get(f"{API}/sales/customers", headers=H("sm"), timeout=20).json()[0]["id"]

    def test_create_order_pending(self, customer_id):
        body = {"customer_id": customer_id, "lines": [
            {"product": "A", "qty": 1, "unit": "box", "unit_price": 100, "discount_pct": 0}]}
        r = requests.post(f"{API}/sales/orders", headers=H("sm"), json=body, timeout=20)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "PENDING"

    def test_order_transitions(self, customer_id):
        body = {"customer_id": customer_id, "lines": [
            {"product": "B", "qty": 1, "unit": "box", "unit_price": 100, "discount_pct": 0}]}
        o = requests.post(f"{API}/sales/orders", headers=H("sm"), json=body, timeout=20).json()
        for s in ("CONFIRMED", "PROCESSING", "DISPATCHED", "DELIVERED"):
            r = requests.post(f"{API}/sales/orders/{o['id']}/transition?status={s}",
                              headers=H("sm"), timeout=20)
            assert r.status_code == 200, f"{s}: {r.status_code} {r.text}"
        r = requests.post(f"{API}/sales/orders/{o['id']}/transition?status=BOGUS",
                          headers=H("sm"), timeout=20)
        assert r.status_code == 400

    def test_exec_only_sees_own_orders(self, customer_id):
        tok, user = _login("se2")
        # create as exec se2
        body = {"customer_id": customer_id, "lines": [
            {"product": "Owned", "qty": 1, "unit": "box", "unit_price": 50, "discount_pct": 0}]}
        own = requests.post(f"{API}/sales/orders", headers=H("se2"), json=body, timeout=20).json()
        r = requests.get(f"{API}/sales/orders", headers=H("se2"), timeout=20)
        assert r.status_code == 200
        ids = {o["id"] for o in r.json()}
        # they should at least see their own
        assert own["id"] in ids
        # and should NOT see orders not assigned/created by them
        for o in r.json():
            assert o.get("created_by") == user["id"] or o.get("assigned_to") == user["id"], \
                f"exec saw foreign order: {o.get('id')}"


# ---------------- Visits ----------------
class TestVisits:
    def test_visit_lifecycle(self):
        customer_id = requests.get(f"{API}/sales/customers", headers=H("sm"), timeout=20).json()[0]["id"]
        body = {"customer_id": customer_id, "purpose": "Demo",
                "scheduled_at": datetime.utcnow().isoformat()}
        v = requests.post(f"{API}/sales/visits", headers=H("sm"), json=body, timeout=20).json()
        assert v["status"] == "PLANNED"
        r = requests.post(f"{API}/sales/visits/{v['id']}/checkin", headers=H("sm"),
                          json={"latitude": 19.07, "longitude": 72.87, "accuracy": 10}, timeout=20)
        assert r.status_code == 200, r.text
        # verify by listing
        visits = requests.get(f"{API}/sales/visits", headers=H("sm"), timeout=20).json()
        my = next((x for x in visits if x["id"] == v["id"]), None)
        assert my and my["status"] == "IN_PROGRESS", f"checkin did not flip status: {my}"
        r2 = requests.post(f"{API}/sales/visits/{v['id']}/checkout", headers=H("sm"),
                           json={"latitude": 19.07, "longitude": 72.87}, timeout=20)
        assert r2.status_code == 200, r2.text
        visits = requests.get(f"{API}/sales/visits", headers=H("sm"), timeout=20).json()
        my = next((x for x in visits if x["id"] == v["id"]), None)
        assert my and my["status"] == "COMPLETED"


# ---------------- Targets ----------------
class TestTargets:
    def test_seeded_targets(self):
        r = requests.get(f"{API}/sales/targets", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        targets = r.json()
        assert len(targets) >= 2, f"expected at least 2 seeded targets, got {len(targets)}"
        for t in targets:
            assert "achieved" in t
            assert "achievement_pct" in t

    def test_exec_cannot_create_target(self):
        tok, user = _login("se1")
        period = datetime.utcnow().strftime("%Y-%m")
        body = {"user_id": user["id"], "period": period, "target_value": 5000}
        r = requests.post(f"{API}/sales/targets", headers=H("se1"), json=body, timeout=20)
        assert r.status_code == 403, f"exec should not be allowed: {r.status_code}"

    def test_manager_can_upsert_target(self):
        tok, _ = _login("se1")
        period = datetime.utcnow().strftime("%Y-%m")
        body = {"user_id": _login("se1")[1]["id"], "period": period, "target_value": 2000000}
        r = requests.post(f"{API}/sales/targets", headers=H("sm"), json=body, timeout=20)
        assert r.status_code == 200, r.text
        # idempotent — second call same period+user
        r2 = requests.post(f"{API}/sales/targets", headers=H("sm"), json=body, timeout=20)
        assert r2.status_code == 200


# ---------------- Team ----------------
class TestTeam:
    def test_team_for_manager(self):
        r = requests.get(f"{API}/sales/team", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        team = r.json()
        assert len(team) >= 2
        sample = team[0]
        for k in ("month_revenue", "month_orders", "leads_assigned", "completed_visits"):
            assert k in sample, f"missing team field {k}: {sample}"

    def test_team_forbidden_for_exec(self):
        r = requests.get(f"{API}/sales/team", headers=H("se1"), timeout=20)
        assert r.status_code == 403


# ---------------- Collections ----------------
class TestCollections:
    def test_list(self):
        r = requests.get(f"{API}/sales/collections", headers=H("sm"), timeout=20)
        assert r.status_code == 200
        assert isinstance(r.json(), list)

    def test_remind_404(self):
        r = requests.post(f"{API}/sales/collections/nonexistent/remind",
                          headers=H("sm"), json={}, timeout=20)
        assert r.status_code == 404


# ---------------- Tasks / Expenses / Leave ----------------
class TestTaskExpenseLeave:
    def test_task_create_and_done(self):
        body = {"title": "TEST_Task1", "due_at": datetime.utcnow().isoformat()}
        t = requests.post(f"{API}/sales/tasks", headers=H("sm"), json=body, timeout=20)
        assert t.status_code == 200, t.text
        tid = t.json()["id"]
        r = requests.post(f"{API}/sales/tasks/{tid}/done", headers=H("sm"), timeout=20)
        assert r.status_code == 200, r.text
        assert r.json().get("ok") is True

    def test_expense_submit_and_approve(self):
        body = {"kind": "TRAVEL", "amount": 500,
                "incurred_on": datetime.utcnow().date().isoformat(),
                "description": "TEST_Expense"}
        e = requests.post(f"{API}/sales/expenses", headers=H("se1"), json=body, timeout=20)
        assert e.status_code == 200, e.text
        eid = e.json()["id"]
        assert e.json()["status"] == "SUBMITTED"
        # exec cannot approve
        r1 = requests.post(f"{API}/sales/expenses/{eid}/decide",
                           headers=H("se1"), json={"action": "APPROVE"}, timeout=20)
        assert r1.status_code == 403, f"exec should not approve: {r1.status_code}"
        # manager can
        r2 = requests.post(f"{API}/sales/expenses/{eid}/decide",
                           headers=H("sm"), json={"action": "APPROVE"}, timeout=20)
        assert r2.status_code == 200, r2.text

    def test_leave_submit_and_approve(self):
        body = {"kind": "CASUAL",
                "from_date": datetime.utcnow().date().isoformat(),
                "to_date": datetime.utcnow().date().isoformat(),
                "reason": "TEST"}
        l = requests.post(f"{API}/sales/leaves", headers=H("se1"), json=body, timeout=20)
        assert l.status_code == 200, l.text
        lid = l.json()["id"]
        r = requests.post(f"{API}/sales/leaves/{lid}/decide",
                          headers=H("se1"), json={"action": "APPROVE"}, timeout=20)
        assert r.status_code == 403
        r2 = requests.post(f"{API}/sales/leaves/{lid}/decide",
                           headers=H("sm"), json={"action": "APPROVE"}, timeout=20)
        assert r2.status_code == 200, r2.text


# ---------------- RBAC ----------------
class TestRBAC:
    def test_procurement_blocked_from_sales(self):
        for path in ("/sales/leads", "/sales/customers", "/sales/quotations",
                     "/sales/orders", "/sales/visits", "/sales/targets",
                     "/sales/team", "/sales/kpis"):
            r = requests.get(f"{API}{path}", headers=H("proc"), timeout=20)
            assert r.status_code == 403, f"{path} should be 403 for procurement, got {r.status_code}"
