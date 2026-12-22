# TraderMemos journal on Homedroid — single deployment wrapper

Master B approved 2026-12-22: try Homedroid first.
Upstream: https://github.com/sinhong2011/TraderMemos (AGPL-3.0), pinned **0.17.0**.

## Why a wrapper (not Docker, not a fork)

- Upstream = 2 Docker containers: Go API (`:8080`) + nginx SPA (`:80`,
  proxies `/api/` → api). The API does **not** serve the web UI itself.
- Homedroid has **no Docker daemon** (Alpine proot; container images are
  unpacked for built-in modules only) and each deployment gets one port.
  Known-good runtimes here: Python (watcher, depth recorder), Node (n8n).
  Go runtime exists upstream but her phone is on old 0.9.7.1-beta and
  TraderMemos needs Go 1.27 — building on-phone is the fragile path.
- API binary is pure Go (`CGO_ENABLED=0`, `modernc.org/sqlite`), and the
  published Docker Hub images are **multi-arch (amd64+arm64)**.
- So `main.py` (stdlib Python, proven runtime) on first start:
  1. pulls `sinhong2011/tradermemos-api:0.17.0` + `-web:0.17.0` arm64
     layers from Docker Hub registry API, verifies sha256 digests,
     extracts only `/server` (+CLI) and the SPA `dist` (~16 MB download for pinned tag — only payload layers,
     one-time; re-fetch only when the pinned tag changes);
  2. runs the API on private `127.0.0.1:18080`;
  3. serves SPA + proxies `/api/`, `/docs`, `/openapi.yaml`, `/healthz`
     on public `$PORT` (3003) — same-origin like upstream nginx, no CORS,
     login **Server** field stays blank.
- No fork to maintain. Update = bump `PINNED_TAG` in `main.py`, push,
  redeploy (migrations run on API boot; DB backups daily by the API).

## Data / persistence

Data dir: `$TM_DATA_DIR`, else `/mnt/homedroid/.tradermemos` (phone Home,
same pattern as `.xau-demo-watcher` / `.xau-depth-recorder`), else `./data`.

```
.tradermemos/
  tradermemos.db (+ -wal/-shm)   SQLite journal
  attachments/                    chart photos per trade
  backups/                        daily API snapshots, keep 14
  payload/                        extracted server binary + web dist + .version
  .jwt_secret                     generated once, 0600, never logged
```

⚠️ Same Homedroid-1.3.0 Home-mount risk as watcher/n8n: do not update
Homedroid past Stage 1 without the backup plan. Back up `.tradermemos/`
(DB + attachments; payload is re-downloadable) with the other Home folders.

## Env (set at deployment creation; launch env is frozen after)

| Var | Value | Notes |
|---|---|---|
| `PORT` | `3003` | public journal port (3000 watcher, 3002 depth taken) |
| `TZ` | `Asia/Phnom_Penh` | |
| `TM_IMAGE_TAG` | *(optional)* | default pinned 0.17.0 in code |
| `TM_DATA_DIR` | *(optional)* | default `/mnt/homedroid/.tradermemos` |

Everything else is set by the wrapper for the API child:
`TM_HTTP_PORT=18080`, `TM_DATABASE_URL=sqlite://<data>/tradermemos.db`,
`TM_ATTACH_DIR`, `TM_BACKUP_DIR`, `TM_JWT_SECRET` (from `.jwt_secret`
file, ≥32 chars, insecure defaults refused), `TM_ALLOW_REGISTRATION=false`,
`TM_ALLOW_INSECURE_JWT=false`, `TM_MARKET_DATA_ENABLED=false`
(Yahoo has no spot XAUUSD — chart photos come from our bot instead),
`TM_ECON_CALENDAR_ENABLED=false`, `TM_SHARE_LINKS_ENABLED=false`,
`TM_MCP_ENABLED=false`, `TM_OCR_ENABLED=false`. No secret needs typing
into the dashboard.

## Deploy steps (parent/browser)

1. **Repo**: create `bunthoeurndim/tradermemos-homedroid` (public is fine —
   no secrets in it; private also works if Homedroid GitHub access allows),
   push this folder's files (`main.py`, `requirements.txt`, `README.md`,
   `.env.example`, `Dockerfile`, `.gitignore`, `tests/`).
   Needs Master B approval card for repo creation/push.
2. **Homedroid deployment**: dashboard → Deployments → new from GitHub repo
   URL, branch `main`, runtime **Python**, port **3003**,
   build command: *(none / `true`)*, start command: `python3 main.py`,
   env `PORT=3003`, `TZ=Asia/Phnom_Penh`. Auto-redeploy on branch change ON
   (same as watcher/depth).
3. **First start** downloads payload (~16 MB, cached/resumable; failure sleeps 60s before exit) — watch logs for
   `payload 0.17.0 ready` then `journal on :3003`. Verify on LAN/phone:
   `http://192.168.18.132:3003/healthz` and the setup wizard loads.
   ⚠️ Claim the owner account **before** publishing the subdomain
   (first visitor could otherwise claim it — same lesson as n8n).
4. **Owner account**: Master B opens the journal, setup wizard creates
   owner (password ≥10 chars) + optional trading account
   (name e.g. `Exness Demo`, broker `Exness`, currency USD).
   Registration stays closed after.
5. **Subdomain**: Cloudflare tunnel `homedroid` ingress
   `journal.bunthoeurn-dim.site → http://localhost:3003` + proxied CNAME
   to the tunnel (same pattern as `xau-depth` → :3002, `n8n` → :5678;
   preserve all existing routes). Verify `https://journal.bunthoeurn-dim.site/healthz`.
   Journal login is the only gate (no Cloudflare Access — card blocker),
   so strong owner password matters; auth routes are rate-limited upstream.
6. **PAT for auto-journal**: Settings → API → create token
   (name `xau-watcher`, no expiry or 365d). Shown once (`tm_pat_…`).
   Store like the chart key: file in watcher data dir
   (`.xau-demo-watcher/.tradermemos_pat`, 0600), never in repo/chat/memory.
7. **Android app** (optional): APK from upstream Releases, server =
   `https://journal.bunthoeurn-dim.site`.

## API shapes for the later auto-journal sync

Auth: `Authorization: Bearer tm_pat_…` (or session JWT). Docs at `/docs`,
spec `/openapi.yaml` (both proxied).

- `GET /api/v1/setup/status`, `POST /api/v1/setup` {email/username+password, account?}
- `POST /api/v1/access-tokens` {name, expires_in_days? 30|90|365} → token once;
  `GET/DELETE /api/v1/access-tokens[/{id}]`
- `GET/POST /api/v1/accounts`
- `POST /api/v1/executions` {account_id, symbol, instrument_type, side
  (buy|sell), quantity, price, fees, commission, executed_at (RFC3339),
  multiplier, details{}} → fills grouped into trades server-side.
  For XAUUSD: quantity = lots, multiplier = 100 (oz/lot) — verify P&L
  math on first backfilled trade before trusting stats.
  ⚠️ `instrument_type: "cfd"` (MT5 importer default for XAUUSD) makes the
  native candle chart/MAE-MFE unavailable; use our chart-photo
  attachments regardless (exact Exness prices).
- `GET /api/v1/trades?account_id&from&to&status`, `GET/PATCH /api/v1/trades/{id}`
  (journal fields: notes, tags, setup, risk/R — confirm field names from
  `/docs` at sync-build time)
- `POST /api/v1/trades/{id}/attachments` multipart field **`file`** (PNG),
  `GET /api/v1/trades/{id}/attachments`, `GET /api/v1/attachments/{id}/file`
- `GET /api/v1/analytics/summary|daily|equity-curve|setup-scorecard|mistake-tax`

## Fallback: Railway

If the arm64 binary will not exec under her Homedroid version's proot
(the one unproven step), Railway: upstream `railway.toml` deploys
`api/Dockerfile` only — attach Volume at `/data`, set `TM_JWT_SECRET`
(≥32 chars) + `TM_CORS_ORIGINS`, and host `web/` on Vercel/Cloudflare
with Server = Railway URL. Or deploy this wrapper's `Dockerfile`
(single service, volume at `/data`, `TM_DATA_DIR=/data`) — same-origin,
no CORS. Trial cost/plan needs her approval first.

## Risks

- **Unproven**: linux/arm64 static Go binary exec under Homedroid
  0.9.7.1-beta proot (Python/Node proven; Go binary is not). First-start
  log decides; fallback above.
- Young upstream (v0.17.0, ~20 stars): pin tag, JSONL logs stay source
  of truth, daily DB snapshots in `backups/`.
- Public subdomain + login-only gate: strong password, registration off,
  share links off, MCP off (wrapper defaults).
- Payload re-download if data dir is wiped; DB/attachments are the
  irreplaceable part — include `.tradermemos/` in Home backups.
