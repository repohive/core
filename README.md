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

The API grants super-admin access to signed-in accounts matching `REPOHIVE_ADMIN_LOGINS`
(GitHub usernames) or `REPOHIVE_ADMIN_EMAILS`. Both accept a comma-separated string or a JSON
list, ignore case and surrounding whitespace, and default to empty. Password signup does not
verify email ownership, so only allowlist addresses of existing accounts whose ownership you
have confirmed.
