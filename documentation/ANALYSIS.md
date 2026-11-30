# Repo Analysis — Student Analytics Platform

> Rewritten 2026-10-11 and re-audited 2026-11-30 against the **current** app. The earlier revision
> described a 2026-07 snapshot of the old Streamlit app (2 files, Excel upload,
> Streamlit Community Cloud) — `app.py`, `.streamlit/` and `runtime.txt` were
> deleted at the FastAPI cutover on 2026-08-29, so that snapshot is obsolete.

## Snapshot

| | |
|---|---|
| **App** | FastAPI + Jinja2 server-rendered dashboard that validates college GitHub accounts and builds cohort analytics from synced account snapshots — there is no spreadsheet-upload step |
| **Location** | `Github-website-/` (git repo; workspace root is just a wrapper folder) |
| **Stack** | Python 3.11+, FastAPI/Uvicorn, Jinja2, ECharts 5.5.1 (CDN, Overview only), pandas, httpx, authlib, Upstash Redis, psycopg3 + Neon Postgres (SQLite fallback), self-hosted MLightCAD/LibreDWG viewer (`static/cad-viewer/`) |
| **Size** | `app/` — 33 Python modules ≈ 23,644 lines (`main.py` 5,408 · `views.py` 4,266 · `db.py` 3,046 · `auth.py` 2,754 · `services.py` 2,377 · `support.py` 834 · `sync.py` 832 · `weekly.py` 556); 31 Jinja2 templates; 39 test files (809 tests) |
| **History** | 642 commits, branch `main`, remote `github.com/Horrid-12/Student-Analytics` |
| **Deploy** | Vercel Python runtime (`vercel.json` → `app/main.py`); crons `/sync/accounts` nightly and `/sync/weekly` on Sundays; GitHub Actions `hackerrank-sync.yml` (daily 00:00 IST / 18:30 UTC), `weekly-announcements.yml` (Sunday 00:00 UTC), and `heavy-sync.yml` (manual `workflow_dispatch`); CodeQL + Dependabot |
| **Tooling** | pytest two-mode parity harness, `scripts/perf_loop.py` timing harness, `run.bat` / `run.sh`, `requirements-dev.txt` |

## Architecture

```
sign-up (4-phase wizard) / Google OAuth → registrar approval (PRN, branch, division, batch, semester)
      → sync (Vercel cron + GitHub Actions + self-sync on login)
      → account_snapshots (Postgres, SQLite fallback)
      → views.py payloads → 10 role-gated pages (+ /admin/poster, /privacy)
```

- **`app/main.py`** — every route, the `auth_gate` middleware, sync/cron endpoints, SSE notifications, CSV/XLSX exports.
- **`app/sync.py`** — snapshot compute (`compute_account_snapshot`, `_student_row`, `sync_one`, `sync_heavy_one`) and the fleet sweep.
- **`app/services.py`** — frozen port of the legacy GitHub/analytics logic (`EXCEL_COLUMNS`, `extract_username`, aggregation semantics, rate-limit handling).
- **`app/views.py`** — page payload builders (`overview_payload`, `fleet_view`, `leaderboards_payload`, …) plus the "My Classes" teaching filter.
- **`app/auth.py`** — HMAC-signed session cookies, roles, `ROLE_PAGES`, college-domain gate, OAuth link-only flows.
- **`app/db.py` · `app/database.py` · `app/schema.sql`** — psycopg3 pool with SQLite fallback and idempotent DDL.
- **`app/hackerrank_client/`** — vendored unauthenticated HackerRank client, snapshot storage and cache.
- **`app/templates/` + `static/`** — Jinja2 pages/partials; `theme.css` / `style.css` / `layout.css` (paper-cream + vermilion palette).
- Root `services.py`, `storage.py`, `ui_helpers.py` are **frozen legacy references** for the two-mode test suite — not part of the running app. (The legacy `api/` directory has been removed.)

Data path: charts are ECharts option objects composed server-side (`views.py`, `templates/macros/echarts.html`) and drawn client-side on Overview only; live updates arrive via visibility-aware notification polling (`/api/notifications`) and Server-Sent Events (`/api/notifications/stream`).

## Strengths

- Clean layering: HTTP (`main.py`) · payload building (`views.py`) · data access (`db.py`) · frozen analytics logic (`services.py`).
- Rate-limit handling is genuinely thoughtful: `X-RateLimit-*` detection, `GITHUB_TOKEN` + `GITHUB_TOKEN_*` rotation, retry/backoff, friendly `RateLimitError` instead of tracebacks.
- Jinja2 autoescape plus the `escape()` helper eliminates the old `unsafe_allow_html` XSS class.
- Two-layer caching (Upstash Redis / in-process, TTL 3600 keyed on URL+token) plus a 120 s view cache with write-time invalidation.
- A real test suite — 809 tests (798 passed, 11 Postgres-env skipped) in two modes, the port checked against the frozen legacy module — with CodeQL and Dependabot on top.
- Performance work is measured, not guessed: `scripts/perf_loop.py`, N+1 removed (475 queries → 1), server-side pagination, cold-start DDL skip (BUG-124).
- Access control is enforced by middleware (`can_access` + `ROLE_PAGES`), not by hiding UI.
- Moderation and audit surfaces exist: leaderboard blacklists, hidden repos, onboarding approve/reject ledger, `audit_log`.

## Issues

### High

1. **BUG-144 (open, P1) — `synced_at` timezone skew.** `app/sync.py` stamps `synced_at` with local wall-clock time (`time.strftime(_SYNC_TIME_FORMAT)` without `time.gmtime()`) while `_parse_synced` reads it as UTC, skewing `_is_fresh()` on non-UTC hosts.

### Medium

2. **Open RBAC question (BUG-128)** — `ROLE_PAGES["student"]` still lists `"Students"` (updated tests assert `200`), so any signed-in student can browse the approved student directory (respecting `privacy_prefs` toggles) unless restricted later.
3. **Sync & scope defects still open** — `sync_heavy_one` wipes healthy snapshots on transient error (BUG-145), `sync_all` runs unbounded without a wall-clock budget (BUG-150), `_faculty_can_review_student` omits semester checks (BUG-149), and `init_schema()` hashes raw `schema.sql` bytes rather than normalizing line endings (BUG-158).
4. **Auth/API hardening gaps** — session fallback key includes public env vars when `AUTH_SECRET` is unset (BUG-146), `GET /api/certificates` authorizes `student_email` but not `student_id` (BUG-148), `POST /certificates/queue` reads an unset `request.state.user_row` (BUG-151), `/api/settings/*` checks auth without staff role (BUG-153), and removed students retain stateless cookie access until expiry (BUG-154).
5. **Dead code still shipping** — `app/charts.py` and `templates/macros/charts.html` (Plotly) have no callers (`plotly` itself was removed from `requirements.txt` in BUG-140); `views.leaderboard_language_rows` / `_section` are unused.

### Low

6. **Minor service & docs drift** — `Team_Active_Dates` slices oldest 90 days instead of newest (BUG-155); `documentation/Taskflow.md` is listed in `.gitignore` while still tracked in git, so its role as the shared roadmap is unresolved.
7. **Env files in the working tree** — `.env.local`, `.env.live` and `.env.prod` sit at the repo root. They are ignored by `.env*`, but they are one `git add -f` (or one `.gitignore` edit) away from being committed — worth a secret scan before any push.
