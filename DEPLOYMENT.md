# Deploying to a single VPS

This directory is a self-contained deployment unit: `backend/` (the API),
`frontend/` (static files), `Caddyfile` + `caddy/` (reverse proxy + auto
HTTPS), and `docker-compose.yml` tying them together. Two containers,
one Caddy instance in front of both.

## 0. Before you do anything else

If you're working from the version of this project that had
`backend/token.json` committed with a live Google OAuth token: **revoke
that token and rotate the OAuth client secret first** — see the top of
this conversation / your project's security notes. Don't deploy until
that's done; a copy of that credential may exist in your git history
even after deleting the working-tree file (see step 5 below).

## 1. Point DNS at this VPS

Two A (and/or AAAA) records, both pointing at this server's public IP:
- `app.example.com` → the frontend
- `api.example.com` → the backend API

Caddy requests a Let's Encrypt certificate for each domain on first
request, which requires DNS to already be resolving — do this first and
give it a few minutes to propagate.

## 2. Configure

```
cp .env.example .env
```

Edit `.env`:
- Replace every `app.example.com`/`api.example.com` placeholder —
  **including inside `${APP_DOMAIN}`/`${API_DOMAIN}` references** — with
  your real domains, spelled out literally. Docker Compose does not
  expand `${VAR}` references written inside `.env` values themselves
  (only inside `docker-compose.yml`), so `ALLOWED_ORIGINS=https://${APP_DOMAIN}`
  left as-is would ship the literal text `${APP_DOMAIN}`, not your
  actual domain.
- Set `PG_DSN` to a real reachable Postgres (a managed one — Neon, RDS,
  etc. — not `localhost`, which won't resolve to anything from inside
  the backend container).
- Generate real secrets, don't leave the `dev-only-secret-change-me` /
  `changeme` placeholders — the app refuses to serve the affected routes
  until you do (fail-closed by design, see `config.py`):
  ```
  python3 -c "import secrets; print(secrets.token_hex(32))"   # ADMIN_TOKEN_SECRET, DRIVE_SESSION_TOKEN_SECRET, TENANT_SESSION_TOKEN_SECRET — a DIFFERENT value for each
  python3 backend/scripts/hash_admin_password.py              # ADMIN_PASSWORD_HASH — then blank out ADMIN_PASSWORD
  ```
- Only fill in the Google Drive / sign-in sections if you're using those
  features — every block is independently optional (see the comments in
  `.env.example`).

## 3. Bring it up

```
docker compose up -d --build
docker compose ps          # both should show "healthy" within ~30s
docker compose logs -f     # structured JSON logs from the backend; Ctrl-C to stop following
```

If `backend` never reaches healthy: `docker compose logs backend` —
by far the most common cause is `PG_DSN` not being reachable from
inside the container.

## 4. Verify

- `https://api.example.com/status` → JSON status response
- `https://app.example.com/` → the app loads and can search/log in

If the frontend loads but every request fails as a CORS error in the
browser console: double-check `ALLOWED_ORIGINS` in `.env` is your real
`https://app.example.com` (not a leftover `${APP_DOMAIN}` — see step 2).

## 5. If a real secret was ever committed to git

Deleting the file isn't enough — it's still in every commit that ever
included it, retrievable by anyone who clones the repo's full history.
After revoking/rotating the actual credential (step 0), scrub it from
history with `git filter-repo` (the actively-maintained tool; `git
filter-branch`/BFG are the older alternatives) — this rewrites commit
hashes, so coordinate with anyone else who has a clone, and treat it as
a one-time operation, not something to run casually.

## Day-2 operations

- **Logs**: `docker compose logs -f backend` — one JSON object per line
  (`LOG_FORMAT=json` in `.env`; set `text` for a locally-readable format
  instead). Every line carries a `request_id` — grep one out of a user's
  bug report to pull every log line for that exact request.
- **Restart after a code change**: `docker compose up -d --build backend`
  (rebuilds just that image; `caddy` doesn't need rebuilding for backend
  changes).
- **Rotate a secret**: edit `.env`, then `docker compose up -d backend`
  (recreates the container with the new env; no rebuild needed).
- **TLS certs**: live in the `caddy-data` volume. `docker compose down`
  does NOT delete named volumes, so certs survive a normal
  stop/restart — only `docker compose down -v` would wipe them (and
  force re-issuing from Let's Encrypt, which is rate-limited).
