# CeraNexus · Usage Guide

> **Tagline**: The operating system for the ceramic industry.
> **Parent**: Projexino · **Product**: CeraNexus · **Type**: Multi-tenant B2B SaaS

This guide walks you through every persona's day in CeraNexus and the key flows behind each module.

---

## Table of contents
1. [The three personas](#the-three-personas)
2. [Demo accounts](#demo-accounts)
3. [Gatekeeper governance](#gatekeeper-governance)
4. [Super Admin walkthrough](#super-admin-walkthrough)
5. [Vendor walkthrough](#vendor-walkthrough)
6. [Buyer walkthrough](#buyer-walkthrough)
7. [White-label tenant portals](#white-label-tenant-portals)
8. [Security model](#security-model)
9. [Architecture cheatsheet](#architecture-cheatsheet)

---

## The three personas

| Persona | Role(s) | Purpose |
|---|---|---|
| Projexino HQ | `SUPER_ADMIN` | Vets every tenant & user. Single source of approval. |
| Ceramic vendor | `VENDOR_ADMIN`, `VENDOR_STAFF` | Manages catalog, bids on RFQs, runs manufacturing milestones. |
| Buyer | `BUYER` | Browses vendors, posts RFQs, awards bids, tracks orders. |

---

## Demo accounts

| Account | Email | Password |
|---|---|---|
| Super Admin | `admin@projexino.com` | `Admin@123` |
| Vendor (Claymont Ceramics) | `demo-vendor@ceranexus.com` | `Demo@123` |
| Buyer | `demo-buyer@ceranexus.com` | `Demo@123` |

All three are pre-seeded and approved.

---

## Gatekeeper governance

Every brand-new registration (vendor or buyer) defaults to `PENDING_APPROVAL`. Until Projexino's Super Admin flips the status to `APPROVED`, the user is bounced to `/pending-approval` and every protected endpoint returns:

```
403 — Pending Super Admin Approval. Your account is not yet activated.
```

This applies even if the user reaches an API directly with their JWT — the gating is enforced server-side on every request.

**Brute-force protection**: 5 failed login attempts from the same IP+email lock the account for 15 minutes (HTTP 429). Lockout resets after a successful login.

---

## Super Admin walkthrough

1. Open the app, click **Sign in** and use the Super Admin credentials.
2. Land on `/admin` — the **control room** shows total tenants, total users, pending tenants, pending users.
3. **Approve tenants**: scroll to "Pending tenant approvals" → click **Approve**. This cascades the approval to every user under that tenant.
4. Visit `/admin/tenants` for full filter/suspend/reject controls. Suspending a tenant also suspends all its users.
5. Visit `/admin/users` to flip individual users (e.g., kick out a vendor staff member without touching the tenant).

> 💡 Actions are POST `/api/admin/tenants/{id}/action` and `/api/admin/users/{id}/action` with body `{"action": "APPROVE" | "REJECT" | "SUSPEND" | "ACTIVATE"}`.

---

## Vendor walkthrough

### 1 · Register
- From the landing page → **Become a vendor**.
- Provide org name (creates a new tenant), email, password, optional slug.
- You'll be redirected to `/pending-approval` until Super Admin approves you (or your tenant).

### 2 · First login (after approval)
You arrive at `/vendor` — the **Overview** tab with stat cards: Catalog items, Open RFQs, Active orders, Order revenue.

### 3 · Customize branding (`/vendor/branding`)
- **Upload your logo** (PNG/JPG/SVG/WebP, ≤ 2MB). The file goes to **Emergent object storage**; the public URL is served from `GET /api/files/{path}` and stored in the tenant document.
- Set primary/secondary colors, address, GSTIN, contact info, portal slug.
- Your portal becomes available at `/t/{slug}` (white-labeled login).

### 4 · Build catalog (`/vendor/catalog`)
Click **Add tile** and fill in the ceramic-native fields:

| Field | Example |
|---|---|
| Tile size | `600x1200mm` |
| Finish | Glossy / Matte / Polished / Rustic / Lappato / Sugar / Carving |
| Batch number | `B-2026-031` |
| Shade / tone code | `TC-04` |
| Grade | Premium / Standard / Commercial |
| Boxes / pallets / price | numeric |

### 5 · Reverse-bid RFQs (`/vendor/rfq`)
- Buyers post RFQs targeting either everyone or your specific tenant.
- Click **Place bid** → enter price-per-box + delivery days.
- You can see the current lowest bid live.

### 6 · Manufacturing milestones (`/vendor/manufacturing`)
- Every awarded RFQ becomes an order with milestones:
  **Raw Material → Kiln Firing → QA → Dispatched**.
- Click **Mark** on the next stage to advance the order. Prior stages are auto-flipped to DONE; the active one pulses.

### 7 · Invite team staff (`/vendor/staff`)
- Vendor Admin only.
- Add full name, email, temp password.
- New staff are created with role `VENDOR_STAFF` + status `PENDING_APPROVAL`. Super Admin must approve them before they can sign in.

---

## Buyer walkthrough

1. Register as buyer at `/register` → wait for Super Admin approval (or use demo buyer).
2. `/buyer` (**Marketplace**) — browse all approved vendors. Click a card to see their public catalog.
3. `/buyer/rfq` — click **New RFQ**, specify tile size, finish, quantity (boxes), and optional target price.
4. Wait for vendor bids. Bids appear sorted by lowest price.
5. Click **Award** on the winning bid → an order is auto-created with milestones.
6. `/buyer/orders` — track each order's stage in real time (the same pipeline the vendor advances).

---

## White-label tenant portals

Every tenant has two equivalent branded entry points:

| Method | URL example |
|---|---|
| **Path-based** | `https://your-host/t/claymont-ceramics` |
| **Query parameter** | `https://your-host/login?tenant=claymont-ceramics` |

Both URLs:
- Fetch `GET /api/public/tenants/{slug}` (no auth required).
- Render the login page with the tenant's logo, company name, and primary color injected as CSS variable `--tenant-primary`.
- The sign-in button itself adopts the tenant's primary color.

This is the application-layer equivalent of true subdomain routing (`claymont.ceranexus.com`) — flip your DNS/ingress when you go live and the same code paths will handle it.

---

## Security model

| Concern | Implementation |
|---|---|
| Auth | JWT (HS256, 12h), bcrypt password hashes, httpOnly cookie + Bearer fallback |
| Multi-tenant isolation | Every vendor query is filtered by `tenant_id` from the JWT (app-layer RLS) |
| Cross-tenant access | Filters on `{id, tenant_id}` → cross-tenant updates/deletes return 404 |
| Gating | `require_approved` dependency: rejects any non-APPROVED account with HTTP 403 |
| Tenant gating | If the tenant itself is not APPROVED, all vendor endpoints 403 even if user is approved |
| Brute force | 5 failures = 15-min lockout per IP+email |
| File uploads | 2 MB cap, allow-list of image MIME types only, stored in Emergent object storage with UUID paths |
| Super Admin protection | `SUPER_ADMIN` user cannot be modified by admin actions (HTTP 400) |

---

## Architecture cheatsheet

```
React 19 + Tailwind + shadcn UI
   │
   │  (axios, withCredentials + Bearer)
   ▼
FastAPI 0.110 (/api prefix, single file: backend/server.py)
   │
   ├── MongoDB (motor) — users, tenants, catalog, rfqs, orders, files, login_attempts
   ├── Emergent Object Storage — logos served via /api/files/{path}
   └── JWT (PyJWT) + bcrypt
```

### Collections
| Collection | Indexes | Notes |
|---|---|---|
| `users` | `email` (unique), `id` (unique) | role + account_status fields |
| `tenants` | `id` (unique), `slug` (unique) | white-label branding nested object |
| `catalog` | `tenant_id` | one doc per tile SKU |
| `rfqs` | `id` (unique) | embedded `bids` array |
| `orders` | `id` (unique) | embedded `milestones` array |
| `login_attempts` | `identifier` (unique) | brute-force tracking |
| `files` | `storage_path` | references to Emergent object storage |

---

## Pro tips
- The animated **Projexino mark** is pure CSS + SVG — no canvas/WebGL, < 4 KB, 60 fps. Variants: `<Logo size={N} />` (full lockup), `variant="mark"`, `variant="projexino"`.
- Color picker in branding shows a live preview at the bottom of the page.
- When a vendor is suspended, all their staff are suspended in one go — the action cascades.
- Demo data is **idempotent** — restarting the backend will not duplicate accounts or catalog items.
