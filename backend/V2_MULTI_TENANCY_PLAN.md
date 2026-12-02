# V2 multi-tenancy plan

Standalone dev notes, same spirit as `V1_SCOPE_DECISIONS.md` — not
`AGENTS.md`, doesn't assume or edit its section numbering. Fold in
wherever it fits once both are open side by side.

This documents the *shape* of multi-tenancy for this app and a small,
ordered list of steps to build it. The scaffolding described here
already exists in the repo (see "What's already scaffolded" below) —
every method in it is a stub that raises `NotImplementedError` pointing
back at the step below that implements it. Pick a step, implement just
that step's stubs, verify against that step's "definition of done,"
move to the next. Don't jump ahead — later steps depend on earlier ones
being real, not just present.

---

## Why this shape (read before implementing anything)

**Tenant boundary = `dataset_id`, not a `tenant_id` column on every
row.** The obvious SaaS pattern is one shared `assets`/`embeddings`
table with a `tenant_id` column and `WHERE tenant_id = ?` on every
query — and that's exactly the pattern that makes tenant-isolation bugs
possible: forget one filter, one tenant sees another tenant's data.
This codebase already does something structurally safer:
`PGVectorClient.get_or_create_collection` (see
`services/pg_vector_store.py`) creates a **separate Postgres table per
dataset**. Making "one tenant = one dataset" the rule turns isolation
from a query-discipline problem into a "you'd have to query a
different table by name" problem. It won't scale to tens of thousands
of tenants (Postgres catalog bloat), but there's no real usage yet, and
by the time that's a real constraint there'll be actual data to decide
the re-architecture with.

**No formal `datasets` table.** `services/dataset_registry.py`'s own
module docstring: a dataset is a naming convention over a few Postgres
tables plus a folder on disk, not a row anywhere. `tenants.default_dataset_id`
is a plain string following that same convention
(`_validate_dataset_id`'s pattern in that file), not a foreign key.
Adding a real `datasets` metadata table later is reasonable but isn't
part of this foundation — don't invent one while implementing the steps
below.

**`users`/`tenants`/`tenant_members` from day one, even though it's
1:1 right now.** Modeling membership as many-to-many now (instead of
"a user just has a tenant_id") costs nothing today and avoids a data
model rebuild the moment a second person needs to join an existing
tenant.

**Identity and permission are two separate OAuth flows, not one.**
The original Drive-connect flow (from the earlier "multi-tenant Drive
base" work) does both at once: one OAuth click both creates the
account and grants Drive access. That's fine as a stopgap, but wrong
for the real product — if login and Drive access are the same token, a
user can't disconnect Drive without losing their account too, and
every new sign-up gets asked for a broad file-access grant before
they've seen any value. Real products (Slack, Notion, Zapier) split
this: a narrow-scope "Sign in with Google" (`openid email` only)
creates the account; a separate "Connect Google Drive" (`drive.file`)
is offered later, only when something actually needs it (e.g. the user
hits Upload with nothing connected). Both flows can reuse the *same*
GCP OAuth client (Google allows multiple registered redirect URIs per
client, and different scope requests per authorization call) — this
doesn't need a third OAuth client, just a second redirect URI and a
second, narrower scope request. See Step 3.

**Everything below is additive to what already exists.** The
single-tenant Drive path (`GOOGLE_OAUTH_TOKEN_FILE`,
`app.state.drive_storage`) and the multi-connection-but-not-multi-tenant
Drive OAuth base (`services/drive_credentials_store.py`,
`controllers/drive_auth_controller.py`, `routes/drive_auth_routes.py` —
keyed on a bare Google identity, no tenant concept) both keep working
untouched until Step 5 explicitly migrates the second one onto
`drive_connections`.

---

## What's already scaffolded

- `services/tenancy/models.py` — `User`, `Tenant`, `TenantMembership`,
  `DriveConnection` dataclasses.
- `services/tenancy/tenancy_store.py` — `TenancyStore`.
  `ensure_tables()` is real (idempotent `CREATE TABLE IF NOT EXISTS`
  for all four tables). Every other method is a stub.
- `services/tenancy/tenancy_service.py` — `TenantContext`,
  `resolve_tenant_context`, `ensure_default_tenant_and_dataset`. All
  stubs.
- `controllers/signin_controller.py` — narrow-scope ("Sign in with
  Google", identity only) OAuth controller. All stubs.
- `routes/signin_routes.py` — `GET /auth/signin/login`,
  `GET /auth/signin/callback`. Both 501. Not registered in `app.py`.
- `routes/tenancy_routes.py` — `GET /tenancy/me`, `POST /tenancy/members`.
  Both 501. Not registered in `app.py`.

None of this is wired into the running app yet. `app.py`,
`dependencies.py`, and `config.py` are untouched by this scaffolding
pass.

---

## Step 1 — users

**Goal:** `users` table CRUD works in isolation — nothing else depends
on more than this yet.

**Files:** `services/tenancy/tenancy_store.py` (`get_or_create_user`,
`get_user`).

**Do:**
- `get_or_create_user`: `INSERT ... ON CONFLICT (email) DO UPDATE SET
  email = EXCLUDED.email RETURNING id, email, created_at` — same
  upsert-and-return shape as `services/drive_credentials_store.py`'s
  `upsert`.
- `get_user`: plain `SELECT ... WHERE id = %s`.

**Definition of done:** a standalone script (or a quick REPL session)
against a real Postgres can call `get_or_create_user("x@example.com")`
twice and get the same `id` back both times; `get_user` on that id
returns it.

**Depends on:** nothing. Can start immediately.

---

## Step 2 — tenants + membership

**Goal:** given a `user_id`, get back a real `Tenant` with a working
`default_dataset_id` — created if it didn't exist, returned unchanged
if it did.

**Files:** `services/tenancy/tenancy_store.py` (`create_tenant`,
`get_or_create_default_tenant`, `set_default_dataset`, optionally
`add_member`/`list_tenants_for_user`), `services/tenancy/tenancy_service.py`
(`ensure_default_tenant_and_dataset`).

**Do:**
- `create_tenant`: one transaction, two inserts (`tenants`, then
  `tenant_members` with `role='owner'`).
- `get_or_create_default_tenant`: look up an existing membership first;
  only `create_tenant` if none exists.
- `ensure_default_tenant_and_dataset` (the service-layer wrapper):
  calls `get_or_create_default_tenant`, and if `default_dataset_id` is
  still `None`, creates a dataset via **the existing**
  `DatasetRegistry` (check the real method name in
  `services/dataset_registry.py` first — reuse it, don't add a second
  dataset-creation path) and calls `set_default_dataset`.

**Definition of done:** calling `ensure_default_tenant_and_dataset`
twice for the same user is idempotent — same tenant, same dataset,
both times. A brand-new user gets a brand-new, empty, real dataset
(confirm it shows up wherever `DatasetRegistry.list_datasets` looks).

**Depends on:** Step 1.

**Login model:** resolved — see Step 3. `ensure_default_tenant_and_dataset`
is called from the sign-in callback there, not from anywhere
Drive-related.

---

## Step 3 — sign-in flow (identity, not permission)

**Goal:** a user can create an account and get an authenticated
session without granting Drive access — Drive is a separate, later,
optional step (Step 5).

**Files:** `controllers/signin_controller.py`, `routes/signin_routes.py`
(both new, both stubs today).

**Do:**
- `build_signin_url`: same shape as
  `controllers/drive_auth_controller.build_login_url`, but scope is
  `openid email` **only** — no `drive.file`, no Drive consent screen at
  all. Reuses `new_state_token` from `drive_auth_controller.py` (a
  plain CSRF-nonce helper, not Drive-specific despite living there —
  fine to import as-is; worth moving to a shared `utils` module if a
  third OAuth flow ever needs it too).
- `handle_signin_callback`: exchange the code, fetch `sub`/`email` from
  Google's userinfo endpoint (identical HTTP calls to
  `drive_auth_controller._exchange_code`/`_fetch_userinfo` — same
  house style, plain `requests`), then:
  1. `user = await tenancy_store.get_or_create_user(email)` (Step 1)
  2. `tenant = await tenancy_service.ensure_default_tenant_and_dataset(tenancy_store, user, registry)` (Step 2)
  3. issue and return a session token — same `utils/admin_auth`
     HMAC scheme as every other session in this app, a **third**
     distinct secret/role (`role="tenant_user"`), separate from both
     `admin_token_secret` and `drive_session_token_secret`.
- `verify_signin_session`: mirrors `drive_auth_controller.verify_session`.

**New env vars this step will need (add when implementing, not
before):** `GOOGLE_OAUTH_SIGNIN_REDIRECT_URI` (second redirect URI
registered on the *same* GCP Web client `GOOGLE_OAUTH_WEB_CLIENT_ID`
already used for Drive — see "Why this shape" above for why no third
client is needed) and `TENANT_SESSION_TOKEN_SECRET`.

**Definition of done:** hitting `/auth/signin/login` shows Google's
consent screen asking for basic profile info **only**, no file access.
Completing it creates exactly one `users` row + one `tenants` row + one
dataset on first login; logging in again returns the same three,
unchanged.

**Depends on:** Step 1, Step 2.

---

## Step 4 — wire it into the running app, fix the isolation gap

**Goal:** an authenticated request resolves to a `TenantContext`
server-side, authenticated by the Step 3 sign-in session (not a Drive
session, not an admin token); no request can name an arbitrary
`dataset_id` and get another tenant's data.

**Files:** `app.py` (build `TenancyStore`, call `ensure_tables()` at
startup, register `routes/signin_routes.py` and
`routes/tenancy_routes.py`), `dependencies.py` (a new
`require_tenant_user` + `get_tenant_context` dependency — shaped like
`require_drive_user`/`get_user_drive_storage` in that file today, but
built on `signin_controller.verify_signin_session`), `routes/tenancy_routes.py`
(implement `GET /tenancy/me` for real, delete its
`HTTPException(501, ...)`), new `controllers/tenancy_controller.py` if
the logic is more than a one-liner.

**Do:**
- `resolve_tenant_context` (service layer, Step 2's file) becomes a
  real FastAPI dependency chain: bearer token (Step 3's session) → user
  identity → `TenantContext`.
- **This is also where the standing `dataset_routes` bug gets fixed for
  real** (see `V1_SCOPE_DECISIONS.md` §4 / `STRUCTURE.md` — it was
  marked done there but isn't, in the actual `app.py`). Any route that
  currently trusts a caller-supplied `dataset_id` should take
  `TenantContext` instead and use `tenant.default_dataset_id` — not a
  request param.

**Definition of done:** `GET /tenancy/me` (authenticated with a Step 3
sign-in token) returns the caller's tenant + dataset. Attempting to
search/index against a `dataset_id` that isn't the caller's resolved
tenant dataset either doesn't work at all (best) or requires a role
check that doesn't exist yet for anyone (acceptable placeholder) — the
point is a **normal** authenticated request can no longer reach another
tenant's data by changing a parameter.

**Depends on:** Step 3.

---

## Step 5 — connect Google Drive (permission, not identity)

**Goal:** an already-signed-in user (Step 3/4) can *additionally*
connect their Drive — a second, optional, later action, never bundled
with account creation.

**Files:** `services/tenancy/tenancy_store.py`
(`upsert_drive_connection`/`get_drive_connection`/`update_drive_tokens`/
`delete_drive_connection`), `controllers/drive_auth_controller.py`
(swap `google_user_id` keying for `tenant_id`, resolved via
`TenantContext` from Step 4 — the caller must already be signed in
before `/auth/google/login` is even offered), `routes/drive_auth_routes.py`
(swap the `require_drive_user` dependency for `require_tenant_user` from
Step 4), `dependencies.py` (`get_user_drive_storage` reads from
`drive_connections` instead of `user_drive_credentials`).

**Do:** this is a port, not a redesign — `services/drive_credentials_store.py`'s
`upsert`/`get`/`update_tokens`/`delete` already do exactly this shape
of work; copy the logic into `TenancyStore`'s drive-connection methods
with `tenant_id` instead of `google_user_id` as the key, same
`utils/crypto.py` encryption. The `drive.file`-scope OAuth exchange
logic itself barely changes — it's the *entry point* that changes (must
now start from an authenticated tenant, never from an anonymous
visitor).

**Definition of done:** `/auth/google/login` 401s for a signed-out
visitor (no session from Step 3) instead of starting an OAuth flow for
them. For a signed-in user, a fresh OAuth connect creates a
`drive_connections` row scoped to their tenant.
`services/drive_credentials_store.py` and the `user_drive_credentials`
table can be retired once this is confirmed working (there's likely no
real data to migrate yet — confirm that before dropping the old table
rather than assuming it).

**Depends on:** Step 4.

---

## Not part of this foundation — later, separate work

- `drive_files` sync-tracking table + incremental sync (diff Drive's
  `modified_time`/checksum against what's indexed, process only
  changed files) — this is the actual Drive **connector**; everything
  above is just auth. Don't start this before Steps 1–5 are solid.
- A background job queue/worker — only matters once sync jobs are slow
  enough to block a request.
- Tenant roles/permissions beyond "owner."
- A formal `datasets` metadata table (see "Why this shape" above).
- Google Picker / access to files that predate a Drive connection —
  out of scope for the `drive.file` OAuth scope this app uses.
- Non-Google sign-in (email/password, other providers) — everything
  above assumes Google is the only identity provider; revisit if that
  stops being true.
- Face/person — already decided as v2, external API, unrelated to any
  of this.
