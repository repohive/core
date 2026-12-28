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
    <a href="https://repohive.stashdev.com/?redirect=false">Website</a> &nbsp;•&nbsp;
    <a href="https://platform.repohive.stashdev.com">Platform</a> &nbsp;•&nbsp;
    <a href="https://docs.repohive.stashdev.com">Docs</a> &nbsp;•&nbsp;
    <a href="https://github.com/apps/repohive">GitHub App</a>
  </p>
</div>

---

**RepoHive** is a self-hosted & SaaS multi-bot engineering maintenance platform. A coordinated hive of 7 specialized autonomous bots (`triage`, `fix`, `review`, `rebase`, `bump_deps`, `plan`, `build`) continuously inspects issues, patches bugs, reviews PRs, rebases stale branches, and upgrades dependencies inside isolated sandboxes—while every GitHub write passes through a deterministic, policy-gated Trusted Write Gate.

## Where Core fits

Core is the backend of RepoHive. The [`repohive/platform`](https://github.com/repohive/platform) console talks to it through a same-origin `/api/*` proxy, and GitHub delivers App webhooks to `POST /webhooks/github`. The same Core runs RepoHive Cloud (`SELF_HOSTED=false`) and Self-Hosted (`SELF_HOSTED=true`).

| Repository | Live URL | Purpose |
| --- | --- | --- |
| [`repohive/core`](https://github.com/repohive/core) | `https://platform.repohive.stashdev.com/api/*` | Backend API, Temporal workers, and shared Python packages (this repo) |
| [`repohive/platform`](https://github.com/repohive/platform) | `https://platform.repohive.stashdev.com` | Logged-in control plane (`/dashboard/*`, same-origin `/api/*` proxy); the operator console is served at root paths (`/`, `/runs`, `/tenants`, …) on `admin.repohive.stashdev.com` |
| [`repohive/site`](https://github.com/repohive/site) | `https://repohive.stashdev.com` | Public marketing site and pricing |
| [`repohive/docs`](https://github.com/repohive/docs) | `https://docs.repohive.stashdev.com` | Searchable documentation site |
| [`repohive/mobile`](https://github.com/repohive/mobile) | `https://platform.repohive.stashdev.com` | Expo and React Native shell for the console |
| [`repohive/libs`](https://github.com/repohive/libs) | Private | Shared `@repohive/tokens`, `@repohive/styles`, and `@repohive/ui-components` packages |
| [`repohive/.github`](https://github.com/repohive/.github) | `https://github.com/repohive` | Organization profile and brand assets |

## Using RepoHive

**Hosted Cloud:** sign up at [platform.repohive.stashdev.com/signup](https://platform.repohive.stashdev.com/signup), install the GitHub App, add your own LLM key, enable repositories within your plan, and merge the setup pull request. See the [Cloud quickstart](https://docs.repohive.stashdev.com/cloud).

**Trigger bots** by opening an issue, opening or updating a pull request, adding a mapped label, or posting a slash command as a new comment on an issue or pull request. The setup wizard maps `/triage`, `/fix`, `/review`, `/rebase`, `/bump-deps`, `/plan`, and `/build`, and Core also accepts the `/repohive <command>` form of any mapped short command. The whole comment body must be the command. Only users with write, maintain, or admin permission on the repository can trigger bots.

## Console and API capabilities

Beyond the 7 bots and the Trusted Write Gate, Core backs these console and API features:

- **Rollbacks:** every GitHub write records a receipt. `POST /api/v1/rollbacks/{receipt_id}/execute` supports all three strategies: `close_pr_delete_branch` (close an unmerged bot PR and delete its branch), `revert_merged_pr` (open a revert PR for a merged change; post-merge conflicts fail with 409 without changing the receipt), and `restore_policy` (restore the previous `.agents/policy.json` snapshot).
- **Live logs and webhook replay:** `GET /api/v1/logs/stream` is a continuous Server-Sent Events stream with keepalive heartbeats, and `POST /api/v1/logs/webhooks/{delivery_id}/replay` re-dispatches a stored GitHub webhook payload through the trigger pipeline.
- **Team RBAC and invites:** `/api/v1/team/*` lists members, creates copyable `/invite/<token>` links with the owner, maintainer, or viewer role, accepts or revokes invites, and updates roles, with last-owner protection.
- **Password reset:** `POST /api/v1/auth/forgot-password` and `POST /api/v1/auth/reset-password` issue 30-minute reset tokens and revoke existing sessions after a reset. Reset emails are sent over SMTP when `SMTP_HOST` is configured (see the configuration table).
- **Slack and Discord incident alerts:** `/api/v1/alerts/channels` manages encrypted incoming webhooks and sends Slack Block Kit or Discord Embed alerts for run failures, approval waits, rollbacks, and kill-switch toggles, with a test delivery endpoint.
- **Scheduled maintenance runs:** `/api/v1/schedules` manages 5-field cron schedules with IANA timezones, supports manual triggers, and a scheduler in the API dispatches due runs.
- **Per-tenant custom sandbox runners:** `/api/v1/settings/sandbox-runner` lets a workspace override the server-wide `SANDBOX_DRIVER` with its own Docker, AWS ECS, or E2B configuration (secrets encrypted).
- **SAML 2.0 SSO and SCIM v2:** `/api/v1/sso/*` serves SP metadata, starts AuthnRequests, and verifies signed ACS responses; `/api/v1/scim/v2/Users` provisions and deprovisions users with SCIM bearer tokens.

Feature availability depends on plan entitlements and, on Self-Hosted, `REPOHIVE_LICENSE_TIER`. See [Plans and Entitlements](https://docs.repohive.stashdev.com/billing-and-entitlements) and the [API reference](https://docs.repohive.stashdev.com/api-reference).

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

Prerequisites: Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), and Docker with the Compose plugin for the local stack.

```bash
# 1. Install dependencies
uv sync --locked --all-packages --dev

# 2. Run quality checks and test suite
uv run ruff check .
uv run lint-imports
uv run pytest -q

# 3. Boot local stack (PostgreSQL, Temporal, API, Worker)
cp .env.example .env
docker compose up --build
```

## Self-Hosting (Linux / Oracle Cloud arm64)

Prerequisites: a Linux server (amd64 or arm64) with Docker Engine and the Docker Compose plugin, Git, and a domain served over public HTTPS.

`docker-compose.prod.yml` runs `postgres`, `temporal`, `api`, and `worker`, and builds `platform` plus the optional `site` and `docs` from sibling checkouts. Ports bind to `127.0.0.1` for reverse-proxying with Caddy automatic HTTPS. Run it from the `core/` directory so the sibling build contexts resolve.

```bash
mkdir -p /opt/repohive && cd /opt/repohive
git clone https://github.com/repohive/core.git
git clone https://github.com/repohive/platform.git
# Optional: git clone https://github.com/repohive/site.git
# Optional: git clone https://github.com/repohive/docs.git

cd core
cp .env.example .env
# Edit .env: keep SELF_HOSTED=true, set REPOHIVE_ENV=production and DEV_AUTH=false,
# set strong POSTGRES_PASSWORD and REPOHIVE_SECRET_KEY, and point DASHBOARD_URL,
# API_PUBLIC_URL, and CORS_ORIGINS at your console domain.

# If you skipped site or docs, remove those services from docker-compose.prod.yml.
export DOCKER_GID=$(stat -c %g /var/run/docker.sock)
docker build -f infra/docker/Dockerfile.sandbox -t repohive/sandbox:latest .
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml run --rm --no-deps api alembic -c packages/db/alembic.ini upgrade head
curl -fsS http://127.0.0.1:8000/api/v1/health

# Scale workers independently as repository load grows
docker compose -f docker-compose.prod.yml up -d --scale worker=3
```

The worker starts bot sandboxes from `repohive/sandbox:latest` through the host Docker socket, so build that image before the first run. Then put the console (`127.0.0.1:3101`) behind HTTPS, route `/webhooks/github` to the API (`127.0.0.1:8000`), open the console, and finish the Guided Setup Wizard: register your own GitHub App, add your LLM key, connect repositories, and merge the setup pull request.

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
| `REPOHIVE_SECRET_KEY` | Secret used to sign state and encrypt workspace GitHub App credentials and LLM keys saved in the console. |
| `PROVIDER_WRAPPING_KEYS`, `PROVIDER_KEY_VERSION` | Base64 32-byte AES-256-GCM wrapping keys for the per-tenant provider key vault. Saving a vault key returns 503 when no wrapping key is configured. |
| `SANDBOX_DRIVER` | Default sandbox driver for the worker: `docker` (default), `ecs`, or `e2b`. A workspace with a custom sandbox runner configured overrides this default. |
| `DOCKER_GID` | Host Docker socket group ID added to the worker container (Compose default `988`). |
| `SMTP_HOST`, `SMTP_PORT` | SMTP server for password-reset emails, for example `smtp.resend.com` on port `587`. When `SMTP_HOST` is empty, no reset email is sent. |
| `SMTP_USERNAME`, `SMTP_PASSWORD` | SMTP login credentials (for Resend, username `resend` and the API key as the password). Leave both empty for an unauthenticated relay. |
| `SMTP_FROM` | Sender address for password-reset emails. Defaults to `no-reply@repohive.stashdev.com`. |
| `SMTP_USE_TLS` | `true` (default) upgrades the SMTP connection with STARTTLS. |
| `REPOHIVE_LICENSE_TIER` | Self-Hosted license tier: `community` (default) unlocks every generally available feature; `enterprise` also unlocks beta features such as scheduled runs and custom sandbox runners. |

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

For the hosted admin console, serve `admin.repohive.stashdev.com` over HTTPS. The console lives at that host's root paths (`/`, `/tenants`, `/tenants/[id]`, `/contacts`, `/runs`, `/audit`), with operator sign-in at `/login`; `/admin` and `/admin/*` return 404 on both the `admin.` and `platform.` hosts. Set `DASHBOARD_URL` and `API_PUBLIC_URL` to `https://platform.repohive.stashdev.com`, add both full HTTPS origins to the `CORS_ORIGINS` JSON array, and set `AUTH_COOKIE_DOMAIN=.repohive.stashdev.com`. All subdomains within that cookie domain must be trusted. Send admin API requests with credentials. To start login, navigate to the platform's OAuth start endpoint with the admin destination URL-encoded.

```text
https://platform.repohive.stashdev.com/api/v1/auth/github/start?return_to=https%3A%2F%2Fadmin.repohive.stashdev.com%2F
```

The signed login state carries the destination. A path starting with a single slash opens on the dashboard. An absolute URL must match a configured dashboard or CORS origin. Invalid destinations fall back to `/dashboard`. Login and logout use the same cookie domain and path with `HttpOnly` and `SameSite=Lax`. Shared-domain cookies require HTTPS. Leave `AUTH_COOKIE_DOMAIN` empty for host-only cookies on localhost or a single-host deployment.

## Plans and entitlements

Plan limits live in [`packages/billing`](packages/billing/src/repohive_billing/entitlements.py). Repository slots count enabled repositories across all installations in a workspace; paused repositories still hold a slot.

| Plan | Active repositories | Concurrent runs | Sandbox minutes / month | Bots | Log retention |
| --- | --- | --- | --- | --- | --- |
| Free | 2, public only | 1 | 60 | triage, fix, review | 7 days |
| Pro | 10, public and private | 3 | 600 | + rebase, bump_deps | 30 days |
| Team | 9,999 | 10 | 3,000 | All 7, including plan and build | 90 days |
| Enterprise | 99,999 | 50 | 20,000 | All 7 | 365 days |

Every plan uses the workspace's own LLM key (BYOK). With `SELF_HOSTED=true`, Stripe is disabled and repository, concurrency, sandbox-minute, private-repository, and bot limits are not enforced. Console feature gates on Self-Hosted unlock every generally available feature regardless of the workspace plan, including approval gates, so held runs can always be approved or rejected. Beta features stay opt-in unless `REPOHIVE_LICENSE_TIER=enterprise`. See [Plans and Entitlements](https://docs.repohive.stashdev.com/billing-and-entitlements).

## License

[MIT](LICENSE) © 2026 RepoHive
