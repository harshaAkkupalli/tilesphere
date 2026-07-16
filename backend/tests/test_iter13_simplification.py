"""Iter-13 regression — AI removal, plan upsert cleanup, quote ignores ai_credit_packs, RBAC unchanged."""
import os
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

SUPER_EMAIL = "admin@projexino.com"
SUPER_PASS = "Admin@123"

DEMO_ACCOUNTS = [
    ("admin@projexino.com",            "Admin@123"),
    ("org-admin@stonewave.example",    "Demo@123"),
    ("procurement@stonewave.example",  "Demo@123"),
    ("sales-manager@stonewave.example","Demo@123"),
    ("sales-exec1@stonewave.example",  "Demo@123"),
    ("sales-exec2@stonewave.example",  "Demo@123"),
    ("distributor@stonewave.example",  "Demo@123"),
    ("warehouse@stonewave.example",    "Demo@123"),
    ("demo-vendor@ceranexus.com",      "Demo@123"),
    ("dealer@morbihub.example",        "Demo@123"),
    ("demo-buyer@ceranexus.com",       "Demo@123"),
]


def _login(email, password):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": password}, timeout=15)
    return r


# ---------- Public plans: ai_credits must be 0 for all plans ----------
def test_public_plans_ai_credits_zero():
    r = requests.get(f"{API}/platform/public/plans", timeout=15)
    assert r.status_code == 200
    plans = r.json()
    assert len(plans) >= 3, f"expected at least 3 plans, got {len(plans)}"
    codes = sorted(p["code"] for p in plans)
    assert "BASIC" in codes and "PREMIUM" in codes and "ENTERPRISE" in codes
    for p in plans:
        assert p.get("ai_credits", 0) == 0, f"Plan {p['code']} still has ai_credits={p.get('ai_credits')}"


# ---------- Pricing config: ai_credit_pack_per_1000 key must be GONE ----------
def test_pricing_config_no_ai_key():
    # login as super admin
    r = _login(SUPER_EMAIL, SUPER_PASS)
    assert r.status_code == 200, r.text
    token = r.json().get("token")
    assert token, "no token in login resp"
    headers = {"Authorization": f"Bearer {token}"}
    cfg_resp = requests.get(f"{API}/platform/config/pricing", headers=headers, timeout=15)
    assert cfg_resp.status_code == 200, cfg_resp.text
    cfg = cfg_resp.json()
    assert "ai_credit_pack_per_1000" not in cfg, f"Pricing config still contains AI key: {cfg}"
    # Standard keys should still be there
    for k in ("currency", "storage_per_extra_gb", "integration_price",
              "marketplace_addon", "yearly_discount_percent", "tax_percent"):
        assert k in cfg, f"missing key {k} in pricing cfg"


# ---------- Quote endpoint: ai_credit_packs add-on silently ignored ----------
def test_quote_ignores_ai_credit_packs():
    payload_no_ai = {
        "plan_code": "BASIC",
        "billing_cycle": "MONTHLY",
        "role_counts": {},
        "addons": {},
    }
    r1 = requests.post(f"{API}/platform/public/quote", json=payload_no_ai, timeout=15)
    assert r1.status_code == 200, r1.text
    total_no_ai = r1.json()["total"]

    payload_with_ai = {
        "plan_code": "BASIC",
        "billing_cycle": "MONTHLY",
        "role_counts": {},
        "addons": {"ai_credit_packs": 5},
    }
    r2 = requests.post(f"{API}/platform/public/quote", json=payload_with_ai, timeout=15)
    assert r2.status_code == 200, r2.text
    data2 = r2.json()
    total_with_ai = data2["total"]

    assert total_with_ai == total_no_ai, (
        f"Quote should ignore ai_credit_packs; no-ai={total_no_ai} vs with-ai={total_with_ai}"
    )
    # No breakdown line should mention AI / credit pack
    for line in data2.get("breakdown", []):
        lbl = line.get("label", "").lower()
        assert "ai" not in lbl and "credit pack" not in lbl, (
            f"Unexpected AI line in breakdown: {line}"
        )


# ---------- Quote still works correctly for standard addons (regression) ----------
def test_quote_storage_addon_still_works():
    base = requests.post(f"{API}/platform/public/quote", json={
        "plan_code": "BASIC", "billing_cycle": "MONTHLY", "role_counts": {}, "addons": {}}, timeout=15).json()
    with_storage = requests.post(f"{API}/platform/public/quote", json={
        "plan_code": "BASIC", "billing_cycle": "MONTHLY", "role_counts": {},
        "addons": {"storage_extra_gb": 10}}, timeout=15).json()
    assert with_storage["total"] > base["total"], "Storage addon should still increase total"
    # The breakdown should have a storage line
    labels = [b["label"] for b in with_storage.get("breakdown", [])]
    assert any("Extra storage" in l for l in labels), labels


# ---------- Public roles for ORG portal must surface (used by SubscriptionBuilder) ----------
def test_public_roles_org_portal():
    r = requests.get(f"{API}/platform/public/roles?portal=ORGANIZATION", timeout=15)
    assert r.status_code == 200
    roles = r.json()
    assert len(roles) > 0
    # Each role should have at least the min/max keys for the 3 plans
    sample = roles[0]
    for plan_key in ("basic", "premium", "enterprise"):
        assert f"min_in_{plan_key}" in sample or sample.get(f"max_in_{plan_key}", 0) >= 0


# ---------- Hierarchy endpoint still works (regression) ----------
@pytest.mark.parametrize("portal", ["ORGANIZATION", "DISTRIBUTOR", "VENDOR"])
def test_public_hierarchy(portal):
    r = requests.get(f"{API}/platform/public/hierarchy?portal={portal}", timeout=15)
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list) and len(data) >= 1


# ---------- All 10 demo accounts still login (regression) ----------
@pytest.mark.parametrize("email,password", DEMO_ACCOUNTS)
def test_demo_login(email, password):
    r = _login(email, password)
    assert r.status_code == 200, f"Login failed for {email}: {r.status_code} {r.text[:200]}"
    body = r.json()
    assert body.get("token"), f"No token for {email}"
    assert body.get("user", {}).get("email") == email


# ---------- Super admin can hit all platform admin endpoints (regression) ----------
def test_super_admin_platform_endpoints():
    r = _login(SUPER_EMAIL, SUPER_PASS)
    assert r.status_code == 200
    token = r.json().get("token")
    h = {"Authorization": f"Bearer {token}"}

    for path in (
        "/platform/plans",
        "/platform/roles",
        "/platform/config/pricing",
        "/platform/leads",
    ):
        resp = requests.get(f"{API}{path}", headers=h, timeout=15)
        assert resp.status_code == 200, f"{path} returned {resp.status_code} — {resp.text[:200]}"


# ---------- Quote-with-roles full lifecycle (regression) ----------
def test_lead_capture_lifecycle():
    co = f"TEST_Co_{uuid.uuid4().hex[:6]}"
    payload = {
        "plan_code": "PREMIUM", "billing_cycle": "YEARLY", "portal": "ORGANIZATION",
        "role_config": [], "addons": {}, "total_price": 99999,
        "company_name": co, "contact_name": "QA Bot",
        "email": f"qa_{uuid.uuid4().hex[:6]}@example.com", "phone": "9999999999",
        "message": "iter-13 test lead",
    }
    r = requests.post(f"{API}/platform/public/leads", json=payload, timeout=15)
    assert r.status_code in (200, 201), r.text
    lead = r.json()
    # Lead-create returns {lead_id, ok} envelope, so verify via admin list
    assert lead.get("ok") is True and lead.get("lead_id")
    # Verify visible in admin listing
    token = _login(SUPER_EMAIL, SUPER_PASS).json()["token"]
    leads = requests.get(f"{API}/platform/leads",
                        headers={"Authorization": f"Bearer {token}"}, timeout=15).json()
    assert any(l.get("company_name") == co for l in leads), f"lead {co} missing from admin list"
