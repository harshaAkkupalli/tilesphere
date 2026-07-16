# TileERP — User Guide

> **Product**: TileERP — **Parent**: Projexino — **Type**: Multi-tenant B2B SaaS for the ceramic industry
> **Live demo**: https://vendor-ceramic-nexus.preview.emergentagent.com

This guide walks through every persona's day in TileERP, with screenshots, exact data inputs, expected results, and where each result is visible.

---

## 1 · Sign-in credentials

All accounts are pre-seeded with status `APPROVED` and **no MFA**. Login at `/login`.

| Persona | Email | Password | Lands on |
|---|---|---|---|
| Super Admin | `admin@projexino.com` | `Admin@123` | `/admin` |
| Org Admin (buyer org) | `org-admin@stonewave.example` | `Demo@123` | `/org` |
| Procurement Manager | `procurement@stonewave.example` | `Demo@123` | `/org` |
| Vendor Admin | `demo-vendor@ceranexus.com` | `Demo@123` | `/vendor` |
| Buyer (marketplace) | `demo-buyer@ceranexus.com` | `Demo@123` | `/buyer` |

Also try the **white-label tenant entry**: `/t/stonewave-buyers` or `/t/claymont-ceramics`.

---

## 2 · Landing page

![landing](screenshots/01_landing.png)

Click **Sign in** (or **Become a vendor** to register a new tenant).

---

## 3 · Login page

![login](screenshots/02_login.png)

The login page lists all demo accounts. If MFA is enabled for a user, after entering email+password you'll see a 6-digit code challenge.

---

## 4 · Super Admin (Projexino HQ)

**Login as** `admin@projexino.com / Admin@123` → lands on `/admin`.

![super admin](screenshots/13_super_admin.png)

**What you can do**
- See pending tenant approvals and approve / reject / suspend.
- Browse all tenants at `/admin/tenants`, all users at `/admin/users`.
- Approving a tenant cascades approval to every user in that tenant.

**Try this**
1. Click **Approve** on any `PENDING_APPROVAL` tenant card → tenant status flips to `APPROVED`, all users under it are unlocked. **Result visible at**: `/admin/tenants` (filter `APPROVED`).
2. Suspend a tenant → all its users get suspended too. **Result visible at**: `/admin/users` (filter `SUSPENDED`).

---

## 5 · Org Admin (Stonewave Buyers)

**Login as** `org-admin@stonewave.example / Demo@123` → lands on `/org`.

![org overview](screenshots/03_org_overview.png)

The Overview shows requisitions, POs, approvals waiting for you, and total open PO value.

### 5.1 · Item master

![items](screenshots/04_items.png)

**Where**: `/org/items`. Pre-seeded with 4 SKUs (clay, feldspar, packaging, finished tile).

**Try this**
1. Click **New item**, enter SKU `RAW-SILICA`, name `Silica sand`, type `RAW`, unit `ton`, reorder level `2`, standard cost `4500`. Save.
2. **Result**: new row appears in table. Audit entry recorded.

### 5.2 · Stock & warehouses

![stock](screenshots/05_stock.png)

**Where**: `/org/stock`. Two warehouses pre-seeded (Main – Morbi, Transit – Mumbai).

**Try this**
1. Click **+ Warehouse** → code `BLR`, name `Bangalore depot` → save.
2. Click **Stock movement** → pick item `Matte tile 600x600`, warehouse `Main`, movement `IN`, qty `120`, unit cost `8500` → Post.
3. **Result**: appears in "Live balances" (`120 @ ₹8500 avg cost`) and "Recent movements". If the item is below its reorder level after an OUT, a yellow "low" badge shows.
4. Try `TRANSFER`: same item from Main → Bangalore, qty `20`. **Result**: Main shows `100`, Bangalore shows `20`. Both balances are weighted-average-cost calculated.

### 5.3 · Quality control

**Where**: `/org/qc`.

**Try this**
1. Click **New inspection** → type `INCOMING`, qty inspected `200`, rejected `5`, overall `PASS`. Add parameters: `Dimensions` expected `600x600 ±0.5` actual `600.2 / 600.1` PASS; `Color` PASS; `Water absorption` PASS.
2. **Result**: inspection number `QC-YYYYMM-XXXXXX` added to the list with PASS badge. Audit entry created.

### 5.4 · Production

**Where**: `/org/production`.

**Try this**
1. Click **New order** → product `Premium Lappato 60x120`, qty `500`, target date today+15. Create.
2. Click **Mark** under "Kiln Firing" → stage progresses, milestone glows active, the previous one is marked done.
3. Continue marking QA → Dispatched. **Result**: order status flips to `COMPLETED` when all 4 stages are done.

### 5.5 · Procurement (Requisitions → POs → GRN)

**Try this — the full procurement loop (with multi-level approval)**
1. **Create PR** at `/org/requisitions` — title `Office floor tiles`, dept `Facilities`, line `Tile 600x600` qty `100` est. price `2000` → total ₹200,000. Save.
2. Click **Submit** on the PR row. Since total > ₹50k, the **2-level approval matrix** activates: Level 1 = PROCUREMENT_MANAGER, Level 2 = ORG_ADMIN. PR status flips to `PENDING_APPROVAL`.
3. **Procurement Manager** (`procurement@stonewave.example`) logs in → bell shows unread notification → `/org/approvals` lists the PR.
4. PM clicks **Approve** → step 1 done, advances to level 2. Now Org Admin sees it in the inbox.
5. Org Admin approves → PR is `APPROVED`. **Audit log records both approval events with actor/IP**.

**Where each step's result shows**
- PR row status: `/org/requisitions`.
- Approval queue: `/org/approvals` (real-time, with bell notification + level counter `1/2`, `2/2`).
- Final audit trail: `/org/audit` (filter `entity_type=purchase_requisition` or `action=approval.approve`).

For **Purchase Orders**, the same flow runs at `/org/purchase-orders`. Once approved, the vendor sees the PO at `/vendor/purchase-orders` and can **Acknowledge** it. Then the buyer posts a **GRN** at `/org/grn`, which auto-updates PO to `PARTIALLY_RECEIVED` or `FULFILLED`.

![approvals](screenshots/08_approvals.png)

### 5.6 · Approval matrix configuration

![rules](screenshots/09_approval_rules.png)

**Where**: `/org/approval-rules`. 6 default rules seeded; you can add more (e.g. require Finance Manager > ₹500k).

**Try this**
1. Click **New rule** → name `Mega PO > ₹500k → Finance + Org Admin`, entity `Purchase Order`, min `500000`, max `0` (= unlimited), levels: L1 `FINANCE_MANAGER` → L2 `ORG_ADMIN`. Save.
2. Now create a PO ≥ ₹500k — it requires 2 levels instead of 1.

### 5.7 · Finance (AR/AP, ledgers, aging, credit notes, payments, reminders)

![invoices](screenshots/06_finance_invoices.png)

**Where**: `/org/finance`. Six tabs: Invoices · Aging · Customer Ledger · Credit notes · Debit notes · Payments.

**Try the full money loop**
1. **Raise invoice** → customer email `acme@buyer.com`, name `ACME Builders`, amount `85000`, tax `15300`, description `FY26 Q1 supply`. **Result**: invoice `INV-YYYYMM-XXXXXX` created with status `OPEN`. Customer ledger gets a `DEBIT 100,300`.
2. **Check aging** tab → ACME shows `₹100,300` in `0-30` bucket.

![aging](screenshots/07_finance_aging.png)

3. **Send reminder** → on the invoice row click **Remind**. **Result**: row recorded in `payment_reminders`; if the customer has a TileERP account, an in-app notification is fired to their bell.
4. **Record payment** → method `NEFT`, amount `50000`, reference `UTR-2026-XYZ`. **Result**:
   - Invoice → `paid_amount=50000`, `outstanding=50300`, status `PARTIALLY_PAID`.
   - Customer ledger gets a `CREDIT 50,000` entry; running balance falls to `50,300`.
5. **Customer ledger** tab → enter `acme@buyer.com` → see chronological debit/credit with running balance.
6. **Credit note** → create a `CN` for ₹5,000 reason `Damaged tiles`. Status starts as `DRAFT` → click **Submit** → **Accept**. On Accept, a `CREDIT 5,000` posts to the ledger and reduces outstanding.

---

## 6 · Procurement Manager (mid-tier role)

Logs in as `procurement@stonewave.example`. Same `/org` workspace but limited:
- Can create PRs and POs.
- Cannot approve at Level 2 (those need ORG_ADMIN).
- Cannot configure approval rules.

**Result of a forbidden action**: HTTP 403 + toast `This step requires ORG_ADMIN, you are PROCUREMENT_MANAGER`.

---

## 7 · Vendor (Claymont Ceramics)

**Login as** `demo-vendor@ceranexus.com / Demo@123` → `/vendor`.

![vendor overview](screenshots/14_vendor_overview.png)

**What you can do**
- `/vendor/branding` — upload logo (Emergent Object Storage), change brand colours, GSTIN, address. Saves are reflected on the white-label login at `/t/claymont-ceramics`.
- `/vendor/catalog` — 4 sample tiles pre-loaded. Add new with full ceramic fields (tile size · finish · batch · shade · grade · boxes).
- `/vendor/rfq` — see RFQs from buyers, place bids, lowest-bid wins (sort indicator visible).
- `/vendor/manufacturing` — kiln-to-dispatch tracker for awarded orders.
- `/vendor/purchase-orders` — POs received from buyer organizations. Click **Acknowledge** on an APPROVED PO to confirm.
- `/vendor/staff` — invite VENDOR_STAFF users (must be approved by Super Admin first).

---

## 8 · Buyer (marketplace)

`/buyer` — browse approved vendors, click a card to view their catalog, post RFQs at `/buyer/rfq`, award winning bids → creates an order → track manufacturing at `/buyer/orders`.

---

## 9 · TOTP MFA

![mfa](screenshots/12_mfa.png)

**Where**: Sidebar → **Two-factor auth** (`/<role>/settings/mfa`).

**Try this**
1. Click **Enable MFA** → QR code + secret displayed.
2. Scan with Google Authenticator / 1Password / Authy.
3. Enter the 6-digit code → MFA turned ON.
4. Sign out and sign in again — after email+password, you'll see the **6-digit code challenge** screen (`/login` form switches to MFA mode).
5. Enter code → in.
6. To disable: same page, enter current code, **Disable MFA**.

Every MFA enable/disable is in the audit log.

---

## 10 · Audit log

![audit](screenshots/11_audit.png)

**Where**: Sidebar → **Audit log** (`/<role>/audit`). Filters by action, entity type, user email.

Every state-change endpoint writes to this collection: PR/PO/GRN create+submit+approve, MFA toggles, branding edits, integration syncs, payment recording, credit/debit note actions, etc. Each entry shows actor email, IP, timestamp, entity ID.

---

## 11 · Integrations — Tally Prime + SAP S/4HANA

![integrations](screenshots/10_integrations.png)

**Where**: `/org/integrations` (Org Admin / Finance Manager only).

### Tally
1. Install Tally Prime → Educational mode is free.
2. In Tally: **F1 → Settings → Connectivity → "Client/Server configuration"** → set Tally as a Server, port `9000`.
3. Run `ngrok http 9000` → copy the `https://abc.ngrok-free.app` URL.
4. In TileERP Integrations card:
   - **Base URL** = ngrok URL
   - **Company name** = your Tally company
   - Toggle **Enabled** → click **Save config**
5. Click **Test sync** → backend POSTs an XML envelope to your Tally URL → result appears in sync log (status code + first 500 chars of response). Failures retry-able from the same card.

### SAP S/4HANA
1. Go to **api.sap.com** → create a free account.
2. Subscribe to **Business Partner API** in the sandbox → grab your **API key**.
3. In TileERP Integrations card:
   - **Base URL** = `https://sandbox.api.sap.com`
   - **API Key** = your sandbox key
   - Toggle **Enabled** → **Save config**
4. **Test sync** → calls `/sap/opu/odata/sap/API_BUSINESS_PARTNER/A_BusinessPartner?$top=5` → result in log table.

**Every sync attempt** is recorded in `integration_logs` with full request/response and audit entry. Mode `MANUAL` requires explicit "Test sync" clicks; `SCHEDULED` will be wired in a future iteration (cron job placeholder).

---

## 12 · White-label per tenant

Each tenant gets its own themed login at:
- `/t/{slug}` — e.g. `/t/stonewave-buyers`, `/t/claymont-ceramics`
- `/login?tenant={slug}` — equivalent query parameter

The page shows the tenant's logo + name + primary colour applied to the sign-in button. No DNS subdomain change needed — true subdomains can be wired later.

---

## 13 · Notifications

The bell in the top-right (every dashboard) polls every 25 seconds. Unread count is shown as a red badge. Click **Mark all read** to clear.

Triggered on: approval requested, approval approved/rejected, PO acknowledged by vendor, GRN posted, payment reminder sent.

---

## 14 · Where to find everything (quick reference)

| You want… | Go to | Persona |
|---|---|---|
| Approve a new tenant | `/admin` | Super Admin |
| Submit a procurement requisition | `/org/requisitions` | Procurement Mgr / Org Admin |
| Approve a PR/PO awaiting you | `/org/approvals` | Org Admin / PM |
| See stock by item & warehouse | `/org/stock` | Org Admin / Inventory Mgr |
| Inspect goods | `/org/qc` | Inventory / Production Mgr |
| Track kiln-to-dispatch | `/org/production` (org) or `/vendor/manufacturing` | Production Mgr / Vendor |
| Raise sales invoice | `/org/finance` → Invoices tab | Finance Mgr / Org Admin |
| See AR aging | `/org/finance` → Aging tab | Finance Mgr |
| Record a payment | `/org/finance` → Record payment | Finance Mgr |
| Issue credit note | `/org/finance` → Credit note | Finance Mgr |
| Send a reminder | `/org/finance` → Invoices → **Remind** | Finance Mgr / CRM Exec |
| Toggle 2FA | sidebar → Two-factor auth | All users |
| See audit trail | sidebar → Audit log | Org Admin / Super Admin |
| Configure Tally / SAP | `/org/integrations` | Org Admin / Finance Mgr |
| Upload vendor logo | `/vendor/branding` | Vendor Admin |
| Invite vendor staff | `/vendor/staff` | Vendor Admin |
| Browse vendor marketplace | `/buyer` | Buyer |
| Post an RFQ as buyer | `/buyer/rfq` | Buyer |

---

## 15 · Quick API smoke (CLI)

```bash
API=$(grep REACT_APP_BACKEND_URL /app/frontend/.env | cut -d= -f2)
TOKEN=$(curl -s -X POST $API/api/auth/login -H "Content-Type: application/json" \
  -d '{"email":"org-admin@stonewave.example","password":"Demo@123"}' | jq -r .token)
curl -s $API/api/inventory/items -H "Authorization: Bearer $TOKEN" | jq '.[] | {sku,name,item_type}'
curl -s $API/api/finance/aging -H "Authorization: Bearer $TOKEN" | jq
```

---

**Need anything else?** The PRD is at `/app/memory/PRD.md`; test credentials at `/app/memory/test_credentials.md`; integration playbook & roadmap inside this guide; full audit log in the UI.
