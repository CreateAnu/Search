# Deploying to Render — free tier

This walks through `render.yaml`'s $0/month combo:

| Piece      | Where               | Why                                                                 |
|------------|---------------------|----------------------------------------------------------------------|
| Backend    | Render free web service | 750 free hours/month, spins down after 15 min idle (~1 min cold start on the next request) |
| Frontend   | Render free static site | Genuinely free, no catches |
| Database   | **Neon** free Postgres, not Render's | Render's free Postgres is deleted 30 days after creation — Neon's free tier doesn't expire and supports pgvector |
| Photos     | **Google Drive** storage backend, not a local disk | Render's free web services can't attach a persistent disk at all — anything on local disk is wiped every restart |

If you'd rather pay for a disk and Render's own Postgres instead of dealing with Neon/Drive, see the note at the bottom — it's a small diff, not a rewrite.

## What you're trading for $0

Read this before you commit to the free path — none of it is a dealbreaker, but you should choose it on purpose:

- **Cold starts.** The backend sleeps after 15 minutes with no traffic. The first request after that takes ~30-60s while it wakes up.
- **One-time Google OAuth setup.** Getting Drive storage working needs a Google Cloud OAuth client and a short local script run once (step 4 below). Not hard, but it's a real extra step a disk wouldn't need.
- **The dataset picker forgets extra datasets across restarts.** This app tracks *which datasets exist* using small local files (`manifest.json` per dataset) under `backend/datasets/`, separate from the actual vector data in Postgres. Without a disk, that bookkeeping resets on every restart:
  - If you only ever use one dataset (the default one — the common case), this self-heals automatically on restart and you won't notice anything.
  - If you create *additional* named datasets, they'll stop showing up in the dataset switcher after a restart — their data isn't deleted (it's still sitting in Neon), it's just not auto-discovered anymore. Reactivating one means passing its id explicitly (e.g. `--dataset <id>` / `--datasets a,b` as a startup arg, or via the dataset API) rather than seeing it in the list.
  - If that matters to you, say so and I can patch `list_datasets()` to also discover datasets by scanning Postgres collection names, which would remove this caveat entirely — it's a small, contained change.

## 0. Before you do anything else

Same as `DEPLOYMENT.md` step 0: if a real Google OAuth token or other secret was ever committed to this repo's history, revoke/rotate it and scrub it from history before pushing anywhere.

## 1. Create the Neon database

1. Sign up at <https://neon.tech> (free, no card) and create a project.
2. Copy the connection string it gives you (includes `sslmode=require`) — you'll paste it into `PG_DSN` in step 3. You don't need to manually run `CREATE EXTENSION vector` — the app does that itself on startup (`CREATE EXTENSION IF NOT EXISTS vector`, see `backend/services/pg_vector_store.py`); Neon allows this for its default role.

## 2. Push to a Git repo

Render deploys from a connected GitHub/GitLab repo, not a zip. Push this project there.

- If `deploy/` **is** the repo root, Render finds `render.yaml` automatically.
- If `deploy/` is a subfolder of a bigger repo, either move `render.yaml` to the repo root and add `rootDir: deploy/backend` / `rootDir: deploy/frontend` to the two services, or set the Blueprint's "Blueprint Path" field to `deploy/render.yaml`.

## 3. First Blueprint sync

Render dashboard → **New > Blueprint** → pick the repo. Render reads `render.yaml` and prompts for every `sync: false` value:

- `PG_DSN` → the Neon connection string from step 1
- `NOMIC_API_KEY` → from <https://atlas.nomic.ai>
- `ALLOWED_ORIGINS`, `API_DOMAIN` → leave as a placeholder for now (e.g. `pending`), you don't know the real URLs yet — fixed in step 5
- `ADMIN_PASSWORD_HASH` → see step 4 below first; you can leave it blank and set it after
- `GOOGLE_DRIVE_ROOT_FOLDER_ID` → see step 4 below; can also be filled in after

Click **Apply**. Both services deploy once (Drive uploads and admin login won't work yet — that's expected until steps 4-5).

## 4. Set up Google Drive storage + the admin password

**Admin password hash** — run locally, once:
```
cd backend
pip install -r requirements.txt
python scripts/hash_admin_password.py
```
Paste the printed value into `search-backend`'s `ADMIN_PASSWORD_HASH` env var (Render dashboard → Environment tab). `ADMIN_TOKEN_SECRET` is already handled (`generateValue: true`).

**Google Drive storage** — also local, one-time:
1. In Google Cloud Console, create an OAuth client of type **Desktop app**, download its JSON.
2. Locally, set `GOOGLE_OAUTH_CLIENT_SECRET_FILE` to that JSON's path and run:
   ```
   python scripts/drive_auth_setup.py
   ```
   This opens a browser, you approve access, and it writes `token.json` locally.
3. In the Render dashboard, on `search-backend` → **Environment** → **Secret Files** → add one named `token.json` with that file's contents pasted in. Render mounts secret files at `/etc/secrets/<filename>` at runtime, which is exactly the path `GOOGLE_OAUTH_TOKEN_FILE` is already set to in `render.yaml` — nothing else to configure.
4. Set `GOOGLE_DRIVE_ROOT_FOLDER_ID` to the id from your target Drive folder's URL (the part after `/folders/`) — any folder you own works.

Both changes trigger a redeploy; `search-backend`'s `/admin` page (password from above) and Drive uploads should work once it's back up.

## 5. Wire the two services together

Once both services have deployed, look up their real hostnames (top of each service's page in the dashboard — looks like `search-backend-ab12.onrender.com`):

- `search-backend` → `ALLOWED_ORIGINS` = `https://search-frontend-xxxx.onrender.com` (your frontend's actual URL, exact match, no trailing slash)
- `search-frontend` → `API_DOMAIN` = `search-backend-xxxx.onrender.com` (your backend's actual hostname, **no** `https://` — the build already adds it)

Each change triggers a redeploy of that service, which is what actually applies it.

## 6. Verify

- `https://<your-backend>.onrender.com/status` → JSON status response (give it a minute if it just spun up)
- `https://<your-frontend>.onrender.com/` → the app loads and can search/log in
- CORS errors in the browser console almost always mean step 5's two values don't exactly match each other's real URLs.

## Keeping the backend warm (optional)

If the 15-minute spin-down/cold-start is annoying for regular use, an external uptime pinger (e.g. a free cron-based ping service) hitting `/status` every ~10 minutes keeps it awake — this uses your 750 free monthly hours faster, so check that budget if you do this. There's no way around this on the free instance type itself; only paid instances stay always-on.

## Using Render's paid tier instead

If you'd rather pay for simplicity — Render's own Postgres + a real disk, no Neon/Drive juggling — that's the version of this Blueprint from before: add back a `databases:` block for Render Postgres, add `plan: starter` and a `disk:` block (mounted at `/app/datasets`) to `search-backend`, and point `PG_DSN` at `fromDatabase` instead of `sync: false`. Say the word and I'll write that version out again.

## Day-2 operations

- **Logs**: Render dashboard's Logs tab per service. Still structured JSON (`LOG_FORMAT=json`), still carries `request_id` per line.
- **Redeploy after a code change**: push to the connected branch.
- **Rotate a secret**: edit the env var (or secret file) in the dashboard; Render restarts the service with the new value.
- **Scaling**: don't raise `search-backend`'s instance count above 1 — it's single-worker by design (in-process dataset cache, see `server.py`'s comment), and the free instance type doesn't support multiple instances anyway.
