# Property Dealer Module — Feature Audit Report

**Branch audited:** `main` (`9010e46`)
**Date:** 2026-12-19

---

## 1. Tech Stack

| Layer | Technology | Evidence |
| :--- | :--- | :--- |
| **Backend** | Python, FastAPI (`>=0.110`), Uvicorn (`>=0.29`), Pydantic v2 (`>=2.6`), `fpdf2>=2.7` (PDF generation) | `backend/requirements.txt`, `backend/app/main.py` |
| **ORM / Database** | SQLAlchemy `>=2.0`. Local default: SQLite (`sqlite:///./rent_aasan.db`). Production: Postgres via `psycopg2-binary>=2.9` (Supabase/Render). Tables auto-created via `Base.metadata.create_all(bind=engine)`. | `backend/app/config.py`, `backend/app/database.py`, `backend/app/main.py` |
| **Auth** | JWT (`HS256`) via `python-jose[cryptography]` + `passlib==1.7.4` / `bcrypt==4.0.1`. OAuth2 Bearer token (`OAuth2PasswordBearer(tokenUrl="/auth/login")`). Role check via `require_role("dealer")`. | `backend/app/auth.py` |
| **Frontend** | React `18.3.1`, React Router `6.26.0`, Vite `5.4.0`, plain CSS (`styles.css`), custom i18n (`EN` / `FA` / `PS` in `i18n.jsx`). | `frontend/package.json`, `frontend/src/App.jsx`, `frontend/src/i18n.jsx` |
| **Hosting / Deploy** | Backend on **Render** (`render.yaml`, free Python web service in `singapore`). Frontend on **Netlify** (`netlify.toml`, builds `frontend/dist`). | `render.yaml`, `netlify.toml` |

---

## 2. Authorization / Scoping Model

All dealer-to-landlord and dealer-to-property access is enforced in `backend/app/deps.py`:
- A dealer can only access a landlord or property if an `ACTIVE` `LandlordDealerLink` exists where `link.dealer_id == user.id` and either `link.property_id == target_property_id` or `link.property_id IS NULL` for the property's landlord.
- `covered_property_ids(db, user.id)` and `linked_landlord_ids(db, user.id)` compute allowed IDs.
- Missing link raises `403`.

---

## 3. Feature Inventory

Every feature below exists in `backend/app/routers/dealers.py` and the corresponding React pages under `frontend/src/pages/`.

### 3.1 Dealer Profile
- **What it does:** Self-service business profile (`business_name`, `phone`, `areas_served`). Also used as the header title on generated agreement PDFs.
- **Endpoints:**
  - `GET /dealers/profile` (**READ**) — returns `DealerProfileOut | None`
  - `POST /dealers/profile` (**WRITE**) — create profile (`409` if already exists)
  - `PUT /dealers/profile` (**WRITE**) — update profile (`404` if not found)
- **DB Table:** `dealer_profiles` (`id`, `user_id`, `business_name`, `phone`, `areas_served`, `created_at`)
- **Files:** `backend/app/routers/dealers.py` (L85–L117), `frontend/src/pages/Agreements.jsx`
- **Status:** Complete

### 3.2 Landlord Linking (My Landlords)
- **What it does:** Dealers can view linked landlords, invite a registered landlord by email, request a link by landlord ID (optionally scoped to a single `property_id`), accept/reject pending links initiated by landlords, and revoke active links.
- **Endpoints:**
  - `GET /dealers/landlords` (**READ**) — list all links for the dealer
  - `POST /dealers/links/invite-landlord` (**WRITE**) — create pending link by landlord email
  - `POST /dealers/links/request` (**WRITE**) — create pending link by `landlord_id`
  - `POST /dealers/links/{link_id}/accept` (**WRITE**) — approve pending link
  - `POST /dealers/links/{link_id}/reject` (**WRITE**) — reject pending link
  - `POST /dealers/links/{link_id}/revoke` (**WRITE**) — revoke active link
- **DB Table:** `landlord_dealer_links` (`id`, `landlord_id`, `dealer_id`, `property_id`, `status`, `initiated_by`, `created_at`)
- **Files:** `backend/app/routers/dealers.py` (L119–L188), `backend/app/link_service.py`, `frontend/src/pages/MyLandlords.jsx`
- **Status:** Complete

### 3.3 Linked Properties
- **What it does:** View all properties covered by active links (read-only for dealers; only landlords create/edit properties).
- **Endpoints:**
  - `GET /dealers/properties` (**READ**) — list covered properties
  - `GET /dealers/properties/{property_id}` (**READ**) — single covered property detail (`403` if unlinked, `404` if missing)
- **DB Table:** `properties` (`id`, `landlord_id`, `title`, `address`, `area`, `city`, `property_type`, `monthly_rent`, `is_occupied`, `created_at`)
- **Files:** `backend/app/routers/dealers.py` (L190–L204), `frontend/src/pages/DealerProperties.jsx`
- **Status:** Complete

### 3.4 Property Listings
- **What it does:** Create, view, update, and delete listings for linked properties (vacancy flag and listing notes). One listing per property (`UniqueConstraint("property_id")`).
- **Endpoints:**
  - `GET /dealers/listings` (**READ**) — list dealer's own listings
  - `POST /dealers/listings` (**WRITE**) — create listing (`409` if already listed)
  - `PUT /dealers/listings/{listing_id}` (**WRITE**) — update `is_vacant`, `listing_notes`
  - `DELETE /dealers/listings/{listing_id}` (**WRITE**) — delete listing
- **DB Table:** `property_listings` (`id`, `property_id`, `is_vacant`, `listed_by`, `listing_notes`, `created_at`)
- **Files:** `backend/app/routers/dealers.py` (L206–L275), `frontend/src/pages/DealerProperties.jsx`
- **Status:** Complete

### 3.5 Client Inquiries / Leads
- **What it does:** Track prospective tenant inquiries on linked properties with statuses `new`, `viewing_scheduled`, `closed`, `lost`, plus optional `viewing_date` and `notes`.
- **Endpoints:**
  - `GET /dealers/inquiries` (**READ**) — list dealer's own inquiries
  - `POST /dealers/inquiries` (**WRITE**) — log new inquiry on linked property
  - `PUT /dealers/inquiries/{inquiry_id}` (**WRITE**) — update inquiry fields/status
  - `DELETE /dealers/inquiries/{inquiry_id}` (**WRITE**) — delete inquiry
- **DB Table:** `inquiries` (`id`, `dealer_id`, `property_id`, `prospective_tenant_name`, `contact_number`, `notes`, `status`, `viewing_date`, `created_at`, `updated_at`)
- **Files:** `backend/app/routers/dealers.py` (L277–L346), `frontend/src/pages/Inquiries.jsx`
- **Status:** Complete

### 3.6 Commissions
- **What it does:** Dealers can list their own commissions and log new commission records against linked properties. (Landlords can mark commissions as paid on the landlord router; dealers cannot update/delete commissions.)
- **Endpoints:**
  - `GET /dealers/commissions` (**READ**) — list dealer's commissions
  - `POST /dealers/commissions` (**WRITE**) — create commission record (`status` defaults to `pending`)
- **DB Table:** `commissions` (`id`, `dealer_id`, `property_id`, `landlord_id`, `amount`, `status`, `deal_closed_date`, `notes`, `created_at`)
- **Files:** `backend/app/routers/dealers.py` (L348–L377), `frontend/src/pages/Commissions.jsx`
- **Status:** Complete (for dealer scope; no dealer-side edit/delete)

### 3.7 Dashboard Summary
- **What it does:** Aggregated overview counts for the dealer: linked landlords count, covered properties count, vacant properties count, open inquiries count (`new` or `viewing_scheduled`), pending commission total, 5 most recent inquiries, and 5 most recent listings.
- **Endpoints:**
  - `GET /dealers/dashboard/summary` (**READ**) — returns `DealerSummaryOut`
- **DB Tables:** `landlord_dealer_links`, `properties`, `inquiries`, `commissions`, `property_listings`
- **Files:** `backend/app/routers/dealers.py` (L379–L423), `frontend/src/pages/DealerDashboard.jsx`
- **Status:** Complete

### 3.8 Rental Agreements & PDF Export
- **What it does:** Draft free-form rental agreements (optionally attached to a linked property/landlord), list/view/delete them, and download a formatted PDF via `fpdf2`.
- **Endpoints:**
  - `GET /dealers/agreements` (**READ**) — list dealer's agreements
  - `GET /dealers/agreements/{agreement_id}` (**READ**) — get single agreement
  - `GET /dealers/agreements/{agreement_id}/pdf` (**READ**) — download generated PDF
  - `POST /dealers/agreements` (**WRITE**) — create agreement
  - `DELETE /dealers/agreements/{agreement_id}` (**WRITE**) — delete agreement
- **DB Table:** `agreements` (`id`, `dealer_id`, `property_id`, `landlord_id`, `title`, `content`, `created_at`, `updated_at`)
- **Files:** `backend/app/routers/dealers.py` (L425–L519), `backend/app/agreement_pdf.py`, `frontend/src/pages/Agreements.jsx`
- **Status:** Complete (no update/edit endpoint for existing agreements)

---

## 4. Features NOT Present in the Dealer Module

To be strictly honest about what exists in code:
- **Tenants management**: No `/dealers/tenants` endpoint exists (tenancies belong to `landlords.py` / `tenants.py`).
- **Rent tracking / rent payments**: No `/dealers/payments` or rent reminder endpoint exists (rent payments belong to `landlords.py` / `tenants.py`).
- **Complaints**: No dealer complaints endpoint exists (`complaints` are only in `landlords.py` / `tenants.py`).
- **Reminders / notifications**: No automated reminder system exists anywhere in the repo.
- **Reports / analytics export**: Only `GET /dealers/dashboard/summary` and agreement PDF download exist.

---

## 5. READ vs WRITE Summary for Phase 3 Chatbot

### READ-type tools (eligible for Phase 3 read-only chatbot)
1. `get_dealer_profile` → `GET /dealers/profile`
2. `list_linked_landlords` → `GET /dealers/landlords`
3. `list_properties` → `GET /dealers/properties`
4. `get_property` → `GET /dealers/properties/{property_id}`
5. `list_listings` → `GET /dealers/listings`
6. `list_inquiries` → `GET /dealers/inquiries`
7. `list_commissions` → `GET /dealers/commissions`
8. `get_dashboard_summary` → `GET /dealers/dashboard/summary`
9. `list_agreements` → `GET /dealers/agreements`
10. `get_agreement` → `GET /dealers/agreements/{agreement_id}`

### WRITE-type tools (require explicit user confirmation before execution)
1. `create_profile` / `update_profile`
2. `invite_landlord` / `request_link` / `accept_link` / `reject_link` / `revoke_link`
3. `create_listing` / `update_listing` / `delete_listing`
4. `create_inquiry` / `update_inquiry` / `delete_inquiry`
5. `create_commission`
6. `create_agreement` / `delete_agreement`
