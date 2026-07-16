"""
Iter-32 backend regression tests.

Covers:
  1. Fresh approval → custom_url uses APP_PUBLIC_URL (no 'emergentcf.cloud')
  2. Backfill endpoint (SUPER_ADMIN) rewrites legacy URLs (custom_url + email body + WhatsApp body)
  3. Pending-registration custom_url is updated in tandem
  4. Backfill is idempotent (second call → updated=0)
  5. Backfill auth guard: ORG_ADMIN gets 403; no token → 401/403
  6. After backfill, zero welcome_messages contain 'emergentcf.cloud'
  7. Auto-backfill on startup keeps DB clean (count == 0)
  8. Regression: /platform/public/plans / /portal/team still work
"""
import os
import uuid
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://vendor-ceramic-nexus.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

SA_EMAIL = "admin@projexino.com"
SA_PASS = "Admin@123"
ORG_ADMIN_EMAIL = "org-admin@stonewave.example"
ORG_ADMIN_PASS = "Demo@123"

APP_PUBLIC_URL_EXPECTED = "https://vendor-ceramic-nexus.preview.emergentagent.com"
LEGACY_HOST = "emergentcf.cloud"


# ────────── Session teardown to clean up iter32 seeded rows ──────────
@pytest.fixture(scope="session", autouse=True)
def cleanup_iter32_data():
    yield
    try:
        import asyncio
        from motor.motor_asyncio import AsyncIOMotorClient
        client = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
        db = client[os.environ.get("DB_NAME", "test_database")]

        async def _cleanup():
            # Delete iter32-seeded artefacts only. We deliberately DO NOT touch
            # anything created before 2026-07-05 unless produced by an iter32 test.
            await db.pending_registrations.delete_many(
                {"$or": [
                    {"email": {"$regex": "iter32", "$options": "i"}},
                    {"company_name": {"$regex": "iter32", "$options": "i"}},
                ]}
            )
            await db.welcome_messages.delete_many(
                {"channel_email.to": {"$regex": "iter32", "$options": "i"}}
            )
            await db.users.delete_many({"email": {"$regex": "iter32", "$options": "i"}})
            await db.tenants.delete_many({"name": {"$regex": "iter32", "$options": "i"}})
        asyncio.run(_cleanup())
    except Exception as e:
        print(f"[teardown] iter32 cleanup skipped: {e}")


# ────────── Fixtures ──────────
@pytest.fixture(scope="session")
def sa_token():
    r = requests.post(f"{API}/auth/login",
                      json={"email": SA_EMAIL, "password": SA_PASS}, timeout=15)
    assert r.status_code == 200, f"SA login failed: {r.status_code} {r.text}"
    tok = r.json().get("access_token") or r.json().get("token")
    assert tok, "No token"
    return tok


@pytest.fixture(scope="session")
def org_admin_token():
    r = requests.post(f"{API}/auth/login",
                      json={"email": ORG_ADMIN_EMAIL, "password": ORG_ADMIN_PASS}, timeout=15)
    if r.status_code != 200:
        pytest.skip(f"Org admin login not available: {r.status_code}")
    return r.json().get("access_token") or r.json().get("token")


@pytest.fixture
def sa_headers(sa_token):
    return {"Authorization": f"Bearer {sa_token}", "Content-Type": "application/json"}


def _register_trial(email, company="iter32 URL Fix Co"):
    payload = {
        "portal": "ORGANIZATION",
        "plan_code": "TRIAL_ORG",
        "billing_cycle": "TRIAL",
        "company_name": company,
        "contact_name": "iter32 Tester",
        "email": email,
        "phone": "+91-9000000000",
    }
    r = requests.post(f"{API}/public/register/init", json=payload, timeout=15)
    assert r.status_code == 200, f"register/init failed: {r.status_code} {r.text}"
    return r.json()["registration_id"]


# ────────── 1. Fresh approval produces a corrected custom_url ──────────
class TestFreshApprovalUrl:
    def test_fresh_approval_uses_app_public_url(self, sa_headers):
        email = f"iter32-fresh-{uuid.uuid4().hex[:8]}@bugrepro.example.com"
        reg_id = _register_trial(email, company=f"iter32 Fresh {uuid.uuid4().hex[:5]}")
        r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=25)
        assert r.status_code == 200, f"approve failed: {r.status_code} {r.text}"
        d = r.json()
        url = d.get("custom_url") or ""
        assert url.startswith(APP_PUBLIC_URL_EXPECTED), \
            f"custom_url should start with {APP_PUBLIC_URL_EXPECTED}, got: {url}"
        assert LEGACY_HOST not in url, f"legacy host leaked: {url}"
        assert "/org-admin/login" in url, f"expected /org-admin/login in {url}"


# ────────── 2. Backfill auth guard ──────────
class TestBackfillAuthGuard:
    def test_no_token_denied(self):
        r = requests.post(f"{API}/admin/welcome-messages/backfill-urls", timeout=15)
        # FastAPI returns 401 or 403 for missing/invalid auth — both are acceptable.
        assert r.status_code in (401, 403), \
            f"expected 401/403 without token — got {r.status_code}: {r.text}"

    def test_org_admin_forbidden(self, org_admin_token):
        r = requests.post(f"{API}/admin/welcome-messages/backfill-urls",
                          headers={"Authorization": f"Bearer {org_admin_token}"}, timeout=15)
        assert r.status_code == 403, \
            f"expected 403 for ORG_ADMIN — got {r.status_code}: {r.text}"
        assert "Super Admin" in r.json().get("detail", "")


# ────────── 3. Backfill endpoint returns proper contract + rewrites legacy rows ──────────
class TestBackfillEndpoint:
    _seeded_msg_id: str | None = None
    _seeded_reg_id: str | None = None

    def test_seed_legacy_welcome_message(self, sa_headers):
        """Directly seed a legacy welcome_message via mongo to verify backfill rewrites it."""
        try:
            import asyncio
            from motor.motor_asyncio import AsyncIOMotorClient
            client = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
            db = client[os.environ.get("DB_NAME", "test_database")]

            # Create a fresh iter32 approved registration first (so we have a real tenant + slug).
            email = f"iter32-legacy-{uuid.uuid4().hex[:8]}@bugrepro.example.com"
            reg_id = _register_trial(email, company=f"iter32 Legacy {uuid.uuid4().hex[:5]}")
            r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                              headers=sa_headers, timeout=25)
            assert r.status_code == 200, r.text

            # Fetch the auto-generated welcome message and downgrade it to a legacy URL.
            lst = requests.get(f"{API}/admin/welcome-messages",
                               headers=sa_headers,
                               params={"registration_id": reg_id}, timeout=15).json()
            assert lst and lst[0].get("id"), "auto-generated welcome message missing"
            msg = lst[0]
            good_url = msg["custom_url"]
            # Build a legacy URL that mimics the buggy cluster hostname.
            legacy = good_url.replace(APP_PUBLIC_URL_EXPECTED,
                                       "https://vendor-ceramic-nexus.cluster-5.preview.emergentcf.cloud")
            body_legacy = ((msg.get("channel_email") or {}).get("body") or "").replace(good_url, legacy)

            async def _downgrade():
                await db.welcome_messages.update_one(
                    {"id": msg["id"]},
                    {"$set": {
                        "custom_url": legacy,
                        "channel_email.body": body_legacy,
                        "channel_whatsapp.body": body_legacy,
                    }}
                )
                await db.pending_registrations.update_one(
                    {"id": reg_id}, {"$set": {"custom_url": legacy}}
                )
            asyncio.run(_downgrade())

            TestBackfillEndpoint._seeded_msg_id = msg["id"]
            TestBackfillEndpoint._seeded_reg_id = reg_id
        except Exception as e:
            pytest.skip(f"Could not seed legacy row (mongo unreachable?): {e}")

    def test_backfill_rewrites_legacy(self, sa_headers):
        assert TestBackfillEndpoint._seeded_msg_id, "seed step skipped"
        r = requests.post(f"{API}/admin/welcome-messages/backfill-urls",
                          headers=sa_headers, timeout=25)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("ok") is True
        assert body.get("app_public_url") == APP_PUBLIC_URL_EXPECTED
        assert isinstance(body.get("scanned"), int)
        assert isinstance(body.get("updated"), int)
        assert body["updated"] >= 1, f"expected to update ≥1 legacy row — {body}"

    def test_seeded_row_rewritten(self, sa_headers):
        """After backfill: custom_url + channel_email.body no longer contain 'emergentcf.cloud'."""
        assert TestBackfillEndpoint._seeded_msg_id, "seed step skipped"
        lst = requests.get(f"{API}/admin/welcome-messages",
                           headers=sa_headers,
                           params={"registration_id": TestBackfillEndpoint._seeded_reg_id},
                           timeout=15).json()
        assert lst, "welcome message list empty"
        m = lst[0]
        assert LEGACY_HOST not in (m.get("custom_url") or ""), \
            f"custom_url still legacy: {m.get('custom_url')}"
        assert (m.get("custom_url") or "").startswith(APP_PUBLIC_URL_EXPECTED)
        body = ((m.get("channel_email") or {}).get("body") or "")
        assert LEGACY_HOST not in body, "channel_email.body still contains legacy host"
        assert (m.get("custom_url") or "") in body, "email body must contain corrected URL"
        assert m.get("backfilled_at"), "backfilled_at stamp missing"

    def test_pending_registration_also_updated(self, sa_headers):
        """Sibling pending_registrations doc should also have its custom_url rewritten."""
        assert TestBackfillEndpoint._seeded_reg_id, "seed step skipped"
        r = requests.get(f"{API}/admin/pending-registrations",
                         headers=sa_headers, timeout=15)
        assert r.status_code == 200, r.text
        row = next((x for x in r.json() if x.get("id") == TestBackfillEndpoint._seeded_reg_id), None)
        assert row, f"seeded registration {TestBackfillEndpoint._seeded_reg_id} not found"
        cu = row.get("custom_url") or ""
        assert LEGACY_HOST not in cu, f"pending_registration.custom_url still legacy: {cu}"
        assert cu.startswith(APP_PUBLIC_URL_EXPECTED), \
            f"pending_registration.custom_url not rewritten: {cu}"

    def test_backfill_idempotent(self, sa_headers):
        """Second call → updated=0 (no more legacy rows)."""
        r = requests.post(f"{API}/admin/welcome-messages/backfill-urls",
                          headers=sa_headers, timeout=25)
        assert r.status_code == 200, r.text
        d = r.json()
        assert d.get("ok") is True
        assert d.get("updated") == 0, f"expected 0 on 2nd run — got {d}"

    def test_no_legacy_rows_remain(self, sa_headers):
        r = requests.get(f"{API}/admin/welcome-messages", headers=sa_headers, timeout=20)
        assert r.status_code == 200
        legacy = [m for m in r.json() if LEGACY_HOST in (m.get("custom_url") or "")]
        assert len(legacy) == 0, \
            f"{len(legacy)} welcome_messages still contain '{LEGACY_HOST}'"


# ────────── 4. Regression: freshly generated custom_url loads as a branded login page ──────────
class TestFreshLoginPageLoads:
    def test_login_page_html_200(self, sa_headers):
        email = f"iter32-page-{uuid.uuid4().hex[:8]}@bugrepro.example.com"
        company = f"iter32 PageCheck {uuid.uuid4().hex[:5]}"
        reg_id = _register_trial(email, company=company)
        r = requests.post(f"{API}/admin/pending-registrations/{reg_id}/approve",
                          headers=sa_headers, timeout=25)
        assert r.status_code == 200, r.text
        url = r.json()["custom_url"]
        # The tenant-slug login page is served by React (SPA). HTTP status must be 200
        # and NOT 401/403/404. The company name is rendered client-side, so we don't assert on HTML.
        page = requests.get(url, timeout=15, allow_redirects=True)
        assert page.status_code == 200, \
            f"tenant login page returned {page.status_code} for {url}"


# ────────── 5. Regression sanity ──────────
class TestRegression:
    def test_public_plans_still_ok(self):
        r = requests.get(f"{API}/platform/public/plans", timeout=15)
        assert r.status_code == 200
        assert isinstance(r.json(), list) and len(r.json()) >= 1

    def test_portal_team_strips_password_hash(self, org_admin_token):
        r = requests.get(f"{API}/portal/team",
                         headers={"Authorization": f"Bearer {org_admin_token}"}, timeout=15)
        if r.status_code == 404:
            pytest.skip("/portal/team not available for this role")
        assert r.status_code == 200, r.text
        for m in r.json():
            assert "password_hash" not in m


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
