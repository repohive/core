<div align="center">
  <picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="assets/banner-light.svg" />
  <img alt="RepoHive — Autonomous multi-bot GitHub repository maintenance" src="assets/banner-light.svg" width="560" />
</picture>
  <h1>RepoHive Core</h1>
  <p><strong>Autonomous maintenance engine, FastAPI control-plane API, Temporal workers, policy runtime, and Docker Compose stack.</strong></p>
  <p>
    <a href="https://platform.repohive.stashdev.com"><img alt="platform.repohive.stashdev.com" src="https://img.shields.io/badge/platform.repohive.stashdev.com-C23E1B?style=flat-square&logo=googlechrome&logoColor=F7F5F0" /></a>
  <a href="https://github.com/repohive/core/actions"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/repohive/core/ci.yml?branch=main&style=flat-square&label=CI&labelColor=181816" /></a>
  <a href="https://github.com/repohive/core/blob/main/LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-181816?style=flat-square&labelColor=181816" /></a>
  <a href="https://github.com/apps/repohive"><img alt="RepoHive GitHub App" src="https://img.shields.io/badge/GitHub%20App-RepoHive-181816?style=flat-square&logo=github&logoColor=F7F5F0" /></a>
  </p>
  <p>
    <a href="https://repohive.stashdev.com">Website</a> &nbsp;•&nbsp;
    <a href="https://platform.repohive.stashdev.com">Platform</a> &nbsp;•&nbsp;
    <a href="https://docs.repohive.stashdev.com">Docs</a> &nbsp;•&nbsp;
    <a href="https://github.com/apps/repohive">GitHub App</a>
  </p>
</div>

---

**RepoHive** is a self-hosted & SaaS multi-bot engineering maintenance platform. A coordinated hive of 7 specialized autonomous bots (`triage`, `fix`, `review`, `rebase`, `bump_deps`, `plan`, `build`) continuously inspects issues, patches bugs, reviews PRs, rebases stale branches, and upgrades dependencies inside isolated sandboxes—while every GitHub write passes through a deterministic, policy-gated Trusted Write Gate.

## RepoHive Organization Layout

| Repository | Live URL | Purpose |
| --- | --- | --- |
| [`repohive/core`](https://github.com/repohive/core) | `https://platform.repohive.stashdev.com/api/*` | Backend API, Temporal workers, and 9 shared Python packages (this repo) |
| [`repohive/site`](https://github.com/repohive/site) | `https://repohive.stashdev.com` | Public SEO marketing site with interactive Live Hive Codebase hero |
| [`repohive/platform`](https://github.com/repohive/platform) | `https://platform.repohive.stashdev.com` | Logged-in control plane (`/dashboard/*`, same-origin `/api/*` proxy) |
| [`repohive/docs`](https://github.com/repohive/docs) | `https://docs.repohive.stashdev.com` | Dedicated searchable documentation site |

## Core Architecture

```
packages/
  contracts/      # Shared Pydantic v2 models, OpenAPI schemas, policy contracts
  db/             # Async SQLAlchemy 2.0, PostgreSQL RLS, migrations & repositories
  policy/         # Deterministic .agents/policy.json evaluator & Trusted Write Gate
  github/         # GitHub App JWT/installation auth, webhooks, PR & comment writer
  llm/            # Multi-provider LiteLLM gateway + AES-256-GCM BYOK key wrapping
  sandbox/        # Ephemeral execution drivers (Docker, AWS ECS, E2B)
  agents/         # 7-bot Hive implementations (triage, fix, review, rebase, bump_deps, plan, build)
  billing/        # Plan catalog, 20 typed feature entitlements, Stripe & self-hosted bypass
  observability/  # Structured logging, SSE run-event bus, OpenTelemetry hooks
services/
  api/            # FastAPI control plane, GitHub webhook receiver, SSE streaming
  worker/         # Temporal workflow & activity workers (independently scalable)
```

### Architectural Invariants (Enforced by `import-linter`)
- **Agents and sandboxes cannot import `repohive_github`**: untrusted code never holds GitHub credentials. All repository writes go through the Trusted Write Gate in the control plane.
- **Core packages never import deployables** (`repohive_api`, `repohive_worker`).

## Local Development

```bash
# 1. Install dependencies
uv sync --all-packages --dev

# 2. Run quality checks and test suite
uv run ruff check .
uv run lint-imports
uv run pytest -q

# 3. Boot local stack (PostgreSQL, Temporal, API, Worker)
cp .env.example .env
docker compose up --build
```

## Self-Hosting (Linux / Oracle Cloud arm64)

`docker-compose.prod.yml` runs the full RepoHive stack (`postgres`, `temporal`, `api`, `worker`, `site`, `platform`, `docs`) bound to `127.0.0.1` for reverse-proxying with Caddy automatic HTTPS:

```bash
cp .env.example .env
# Edit .env with production POSTGRES_PASSWORD, GitHub App keys, and LLM keys
docker compose -f docker-compose.prod.yml up -d --build

# Scale workers independently as repository load grows
docker compose -f docker-compose.prod.yml up -d --scale worker=3
```

See [`docs.repohive.stashdev.com/self-hosting`](https://docs.repohive.stashdev.com/self-hosting) for the full Caddyfile, firewall, and GitHub App setup guide.

## Cloud and self-hosted configuration

`SELF_HOSTED=true` (the Compose default) bypasses Stripe billing and plan enforcement. Workspace owners can create their own GitHub App through the setup wizard or enter its credentials in Settings. Set `SELF_HOSTED=false` for Cloud, configure the shared GitHub App below, and set `DEV_AUTH=false`. Set a strong `REPOHIVE_SECRET_KEY` shared by the API and workers for signed state and workspace secrets.

| Setting | Purpose |
| --- | --- |
| `GITHUB_APP_ID`, `GITHUB_APP_SLUG` | Numeric GitHub App ID for signing requests and public slug for the installation link. |
| `GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_PRIVATE_KEY_PATH` | Supply the PEM inline (actual or escaped newlines), or mount the PEM in both API and worker and supply its container path. The inline value takes precedence. |
| `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET` | OAuth credential pair from the hosted GitHub App used to verify installation access. If both are empty, the API uses the sign-in credential pair, which must then belong to the same GitHub App. |
| `GITHUB_WEBHOOK_SECRET` | Shared secret configured on the hosted App for verifying webhook deliveries. |
| `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` | OAuth credentials for user sign-in. Register `{API_PUBLIC_URL}/api/v1/auth/github/callback` on the sign-in app. |
| `STRIPE_API_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRICES` | Cloud billing API key, signing secret for `/api/v1/billing/webhook`, and JSON mapping of plan names such as `PRO` and `TEAM` to Stripe price IDs. |

### One-click Cloud GitHub App installation

1. In the hosted GitHub App settings, enable **Request user authorization (OAuth) during installation**. Set both the **Setup URL** and the **first Callback URL** to `https://platform.repohive.stashdev.com/api/v1/github/install/callback`. GitHub uses the first callback URL for authorization during installation. [GitHub installation authorization](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-user-access-token-for-a-github-app#generating-a-user-access-token-when-a-user-installs-your-app)
2. Set the webhook URL to `https://platform.repohive.stashdev.com/webhooks/github` and enter the matching webhook secret. Route both `/api/*` and `/webhooks/github` to the API. For other deployments, substitute the public API origin.
3. Sign in to the workspace, open **Dashboard → Setup**, and follow the GitHub installation link. Select the account and repositories on GitHub and authorize the App. Keep the workspace session active through the callback.

The callback checks App visibility, exchanges the OAuth code, and pages through `GET /user/installations` with the user token. Without a code, only a personal installation whose account login matches the session user's GitHub-verified login (case-insensitive) can be linked. An organization installation requires OAuth. The database enforces one workspace per installation, and **Sync** refreshes only active links in the current workspace. When the hosted App is configured, a workspace-signed webhook can introduce a new link only after GitHub confirms the installation belongs to that workspace's own App.

On success the callback redirects to `/dashboard/setup?github_installed=1&repos=<count>` on `DASHBOARD_URL`. The setup page can use the `github_error` query parameter to display the following outcomes.

| `github_error` | Meaning and recovery |
| --- | --- |
| `pending_approval` | Ask a GitHub organization owner to approve the installation request. |
| `missing_session` | Sign in and restart installation from the workspace. |
| `workspace_mismatch` | The installation started in another workspace. Open Setup in the intended workspace and start again. |
| `install_oauth_required` | Enable installation-time user authorization on the App and authorize the installation. |
| `install_oauth_unconfigured` | Configure a complete App OAuth credential pair. |
| `install_oauth_failed` | GitHub did not issue a user token. Check the credentials and restart installation for a fresh code. |
| `github_login_required` | Sign in via GitHub to verify the personal account login, or use installation-time OAuth. |
| `installation_access_denied` | The authorizing user lacks access to this installation, or the personal account login differs. Retry with the owning account. |
| `installation_in_use` | The installation already belongs to another workspace. Open its existing workspace. |
| `github_api` | GitHub lookup or repository sync failed. Check the App credentials and retry. |

### Super-admin API and admin subdomain

The API grants super-admin access to signed-in accounts matching `REPOHIVE_ADMIN_LOGINS`
(GitHub usernames) or `REPOHIVE_ADMIN_EMAILS`. Both accept a comma-separated string or a JSON
list, ignore case and surrounding whitespace, and default to empty. Password signup does not
verify email ownership, so only allowlist addresses of existing accounts whose ownership you
have confirmed.

`GET /api/v1/auth/me` returns `is_admin`. The API enforces the allowlist on every `/api/v1/admin/*` request, including the instance overview, tenant and repository controls, contacts, runs, cancellations, and audit logs.

For the hosted admin console, serve `admin.repohive.stashdev.com` over HTTPS. Set `DASHBOARD_URL` and `API_PUBLIC_URL` to `https://platform.repohive.stashdev.com`, add both full HTTPS origins to the `CORS_ORIGINS` JSON array, and set `AUTH_COOKIE_DOMAIN=.repohive.stashdev.com`. All subdomains within that cookie domain must be trusted. Send admin API requests with credentials. To start login, navigate to the platform's OAuth start endpoint with the admin destination URL-encoded.

```text
https://platform.repohive.stashdev.com/api/v1/auth/github/start?return_to=https%3A%2F%2Fadmin.repohive.stashdev.com%2F
```

The signed login state carries the destination. A path starting with a single slash opens on the dashboard. An absolute URL must match a configured dashboard or CORS origin. Invalid destinations fall back to `/dashboard`. Login and logout use the same cookie domain and path with `HttpOnly` and `SameSite=Lax`. Shared-domain cookies require HTTPS. Leave `AUTH_COOKIE_DOMAIN` empty for host-only cookies on localhost or a single-host deployment.
