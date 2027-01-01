from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from repohive_billing import FeatureKey, resolve_all_entitlements
from repohive_contracts import (
    RepoEnvironment,
    RepoPolicy,
    RepositoryDTO,
    StackDetectionDTO,
)
from repohive_db import (
    GithubInstallation,
    Repository,
    Tenant,
)
from repohive_db.alerts import send_incident_alert
from repohive_github import GitHubBaseReader

from .runtime import scoped

log = structlog.get_logger()

STACK_PRESETS: dict[str, dict[str, Any]] = {
    "python-uv": {
        "base_image": "python:3.12-slim",
        "setup_commands": ["uv sync --frozen"],
        "verify_setup": "uv sync --frozen",
        "verify_commands": ["uv run ruff check .", "uv run pytest -q"],
        "network_allowlist": ["pypi.org", "files.pythonhosted.org"],
    },
    "node-npm": {
        "base_image": "node:22-slim",
        "setup_commands": ["npm ci"],
        "verify_setup": "npm ci",
        "verify_commands": ["npm test"],
        "network_allowlist": ["registry.npmjs.org"],
    },
    "node-pnpm": {
        "base_image": "node:22-slim",
        "setup_commands": ["corepack enable", "pnpm install --frozen-lockfile"],
        "verify_setup": "pnpm install --frozen-lockfile",
        "verify_commands": ["pnpm lint", "pnpm test"],
        "network_allowlist": ["registry.npmjs.org"],
    },
    "node-yarn": {
        "base_image": "node:22-slim",
        "setup_commands": ["corepack enable", "yarn install --frozen-lockfile"],
        "verify_setup": "yarn install --frozen-lockfile",
        "verify_commands": ["yarn lint", "yarn test"],
        "network_allowlist": ["registry.npmjs.org", "registry.yarnpkg.com"],
    },
    "node-bun": {
        "base_image": "oven/bun:1-slim",
        "setup_commands": ["bun install --frozen-lockfile"],
        "verify_setup": "bun install --frozen-lockfile",
        "verify_commands": ["bun test"],
        "network_allowlist": ["registry.npmjs.org"],
    },
    "go": {
        "base_image": "golang:1.23-bookworm",
        "setup_commands": ["go mod download"],
        "verify_setup": "go mod download",
        "verify_commands": ["go vet ./...", "go test ./..."],
        "network_allowlist": ["proxy.golang.org", "sum.golang.org"],
    },
    "rust": {
        "base_image": "rust:1.83-slim",
        "setup_commands": ["cargo fetch"],
        "verify_setup": "cargo fetch",
        "verify_commands": ["cargo clippy --all-targets", "cargo test"],
        "network_allowlist": ["crates.io", "static.crates.io"],
    },
    "custom": {
        "base_image": "ubuntu:24.04",
        "setup_commands": [],
        "verify_setup": None,
        "verify_commands": ["make test"],
        "network_allowlist": [],
    },
}


async def _read_content_file(access, path: str, ref: str) -> str | None:
    try:
        data = await access.get(f"/contents/{path}", params={"ref": ref}, contents="read")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise
    if not isinstance(data, dict):
        return None
    raw = data.get("content")
    if not isinstance(raw, str):
        return None
    if data.get("encoding") == "base64":
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    return raw


def _node_verify_commands(runner: str, scripts: dict[str, Any]) -> tuple[list[str], list[str]]:
    cmds: list[str] = []
    reasons: list[str] = []
    for name in ("typecheck", "lint", "test"):
        script = scripts.get(name)
        if not isinstance(script, str) or not script.strip():
            continue
        if name == "test" and "no test specified" in script.lower():
            reasons.append("Skipped default npm stub test script")
            continue
        if runner == "npm":
            cmd = "npm test" if name == "test" else f"npm run {name}"
        elif runner == "pnpm":
            cmd = f"pnpm {name}"
        elif runner == "yarn":
            cmd = f"yarn {name}"
        else:
            cmd = "bun test" if name == "test" else f"bun run {name}"
        cmds.append(cmd)
        reasons.append(f"Found package.json script '{name}' -> {cmd}")
    if not cmds and isinstance(scripts.get("build"), str) and scripts["build"].strip():
        cmd = f"{runner} run build" if runner in {"npm", "bun"} else f"{runner} build"
        cmds.append(cmd)
        reasons.append(f"Found package.json script 'build' -> {cmd}")
    return cmds, reasons


async def detect_repo_stack(access, repo: Repository) -> StackDetectionDTO:
    ref = repo.default_branch or "main"
    entries: list[dict[str, Any]] = []
    try:
        root = await access.get("/contents", params={"ref": ref}, contents="read")
        if isinstance(root, list):
            entries = [e for e in root if isinstance(e, dict) and isinstance(e.get("name"), str)]
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
    names = {e["name"] for e in entries}
    detected_files = sorted(names)[:30]
    reasons: list[str] = []

    # Node / JS / TS detection
    if (
        "package.json" in names
        or "pnpm-lock.yaml" in names
        or "yarn.lock" in names
        or "package-lock.json" in names
        or "bun.lockb" in names
        or "bun.lock" in names
    ):
        pkg: dict[str, Any] = {}
        if "package.json" in names:
            raw_pkg = await _read_content_file(access, "package.json", ref)
            if raw_pkg:
                try:
                    parsed = json.loads(raw_pkg)
                    if isinstance(parsed, dict):
                        pkg = parsed
                except ValueError:
                    reasons.append("package.json could not be parsed as JSON")
        has_deps = any(
            isinstance(pkg.get(k), dict) and len(pkg[k]) > 0
            for k in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
        )
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}

        if "pnpm-lock.yaml" in names:
            stack, runner, has_lock = "node-pnpm", "pnpm", True
            setup_cmds = ["corepack enable", "pnpm install --frozen-lockfile"]
            verify_setup = "pnpm install --frozen-lockfile"
            reasons.append("Found pnpm-lock.yaml -> node-pnpm")
        elif "yarn.lock" in names:
            stack, runner, has_lock = "node-yarn", "yarn", True
            setup_cmds = ["corepack enable", "yarn install --frozen-lockfile"]
            verify_setup = "yarn install --frozen-lockfile"
            reasons.append("Found yarn.lock -> node-yarn")
        elif "bun.lockb" in names or "bun.lock" in names:
            stack, runner, has_lock = "node-bun", "bun", True
            setup_cmds = ["bun install --frozen-lockfile"]
            verify_setup = "bun install --frozen-lockfile"
            reasons.append("Found bun lockfile -> node-bun")
        elif "package-lock.json" in names:
            stack, runner, has_lock = "node-npm", "npm", True
            setup_cmds = ["npm ci"] if has_deps else []
            verify_setup = "npm ci" if has_deps else None
            reasons.append(
                "Found package-lock.json -> node-npm"
                + (" (no dependencies declared -> no setup commands)" if not has_deps else "")
            )
        else:
            stack, runner, has_lock = "node-npm", "npm", False
            if has_deps:
                setup_cmds = ["npm install"]
                verify_setup = "npm install"
                reasons.append("Found package.json with dependencies and no lockfile -> node-npm (npm install)")
            else:
                setup_cmds = []
                verify_setup = None
                reasons.append("Found package.json with no dependencies and no lockfile -> node-npm with no setup commands")

        preset = STACK_PRESETS[stack]
        verify_cmds, script_reasons = _node_verify_commands(runner, scripts)
        reasons.extend(script_reasons)
        if not verify_cmds:
            verify_cmds = list(preset["verify_commands"])
            reasons.append(f"No standard scripts found in package.json; defaulting verify to {verify_cmds}")

        return StackDetectionDTO(
            repo_id=repo.id,
            full_name=repo.full_name,
            stack=stack,
            base_image=preset["base_image"],
            setup_commands=setup_cmds,
            verify_setup=verify_setup,
            verify_commands=verify_cmds,
            network_allowlist=list(preset["network_allowlist"]),
            has_dependencies=has_deps,
            has_lockfile=has_lock,
            detected_files=detected_files,
            reasons=reasons,
        )

    # Python / uv
    if "uv.lock" in names or "pyproject.toml" in names or "requirements.txt" in names:
        preset = STACK_PRESETS["python-uv"]
        has_lock = "uv.lock" in names
        if has_lock:
            setup_cmds = ["uv sync --frozen"]
            verify_setup = "uv sync --frozen"
            reasons.append("Found uv.lock -> python-uv (uv sync --frozen)")
        elif "pyproject.toml" in names:
            setup_cmds = ["uv sync"]
            verify_setup = "uv sync"
            reasons.append("Found pyproject.toml -> python-uv (uv sync)")
        else:
            setup_cmds = ["pip install -r requirements.txt"]
            verify_setup = "pip install -r requirements.txt"
            reasons.append("Found requirements.txt -> python-uv")
        return StackDetectionDTO(
            repo_id=repo.id,
            full_name=repo.full_name,
            stack="python-uv",
            base_image=preset["base_image"],
            setup_commands=setup_cmds,
            verify_setup=verify_setup,
            verify_commands=list(preset["verify_commands"]),
            network_allowlist=list(preset["network_allowlist"]),
            has_dependencies=True,
            has_lockfile=has_lock,
            detected_files=detected_files,
            reasons=reasons,
        )

    # Go
    if "go.mod" in names:
        preset = STACK_PRESETS["go"]
        has_lock = "go.sum" in names
        reasons.append("Found go.mod -> go")
        return StackDetectionDTO(
            repo_id=repo.id,
            full_name=repo.full_name,
            stack="go",
            base_image=preset["base_image"],
            setup_commands=list(preset["setup_commands"]),
            verify_setup=preset["verify_setup"],
            verify_commands=list(preset["verify_commands"]),
            network_allowlist=list(preset["network_allowlist"]),
            has_dependencies=True,
            has_lockfile=has_lock,
            detected_files=detected_files,
            reasons=reasons,
        )

    # Rust
    if "Cargo.toml" in names:
        preset = STACK_PRESETS["rust"]
        has_lock = "Cargo.lock" in names
        reasons.append("Found Cargo.toml -> rust")
        return StackDetectionDTO(
            repo_id=repo.id,
            full_name=repo.full_name,
            stack="rust",
            base_image=preset["base_image"],
            setup_commands=list(preset["setup_commands"]),
            verify_setup=preset["verify_setup"],
            verify_commands=list(preset["verify_commands"]),
            network_allowlist=list(preset["network_allowlist"]),
            has_dependencies=True,
            has_lockfile=has_lock,
            detected_files=detected_files,
            reasons=reasons,
        )

    preset = STACK_PRESETS["custom"]
    reasons.append("No recognized stack manifest found at repository root -> custom")
    return StackDetectionDTO(
        repo_id=repo.id,
        full_name=repo.full_name,
        stack="custom",
        base_image=preset["base_image"],
        setup_commands=[],
        verify_setup=None,
        verify_commands=list(preset["verify_commands"]),
        network_allowlist=[],
        has_dependencies=False,
        has_lockfile=False,
        detected_files=detected_files,
        reasons=reasons,
    )


async def resolve_tenant_entitlements(s, settings) -> dict[str, Any]:
    tid = s.info["tenant_id"]
    tenant = await s.get(Tenant, tid)
    if tenant is None:
        return {}
    return await resolve_all_entitlements(
        s, plan=tenant.plan, is_self_hosted=settings.self_hosted
    )


def gated_agents_for_entitlements(entitlements: dict[str, Any] | None) -> set[str]:
    if not entitlements:
        return set()
    agent_feature_map = {
        "triage": FeatureKey.AGENT_TRIAGE.value,
        "fix": FeatureKey.AGENT_FIX.value,
        "review": FeatureKey.AGENT_REVIEW.value,
        "rebase": FeatureKey.AGENT_REBASE_MERGE.value,
        "bump_deps": FeatureKey.AGENT_BUMP_DEPS.value,
        "plan": FeatureKey.AGENT_PLAN_BUILD.value,
        "build": FeatureKey.AGENT_PLAN_BUILD.value,
    }
    gated: set[str] = set()
    for ag, fkey in agent_feature_map.items():
        feat = entitlements.get(fkey)
        if feat is not None and not feat.allowed:
            gated.add(ag)
    return gated


def repo_to_dto(repo: Repository, entitlements: dict[str, Any] | None = None) -> RepositoryDTO:
    deployed = dict(repo.deployed_agents_json or {})
    gated = gated_agents_for_entitlements(entitlements)
    gated_enabled = sorted(ag for ag, is_on in deployed.items() if is_on and ag in gated)
    return RepositoryDTO(
        id=repo.id,
        tenant_id=repo.tenant_id,
        installation_id=repo.installation_id,
        github_id=repo.github_id,
        full_name=repo.full_name,
        default_branch=repo.default_branch,
        is_private=repo.is_private,
        enabled=repo.enabled,
        paused=repo.paused,
        paused_reason=repo.paused_reason,
        activation_status=getattr(repo, "activation_status", "not_activated") or "not_activated",
        activation_checked_at=getattr(repo, "activation_checked_at", None),
        activation_pr_url=getattr(repo, "activation_pr_url", None),
        activation_error=getattr(repo, "activation_error", None),
        deployed_agents=deployed,
        gated_agents_enabled=gated_enabled,
        policy_summary=getattr(repo, "policy_summary_json", None),
    )


async def check_repo_activation_health(
    s,
    request,
    repo: Repository,
    *,
    fire_alert: bool = True,
) -> Repository:
    now = datetime.now(UTC)
    prev_status = repo.activation_status
    install = await s.scalar(
        scoped(s, GithubInstallation).where(GithubInstallation.id == repo.installation_id)
    )
    if install is None or install.suspended_at is not None:
        repo.activation_status = "app_access_lost"
        repo.activation_error = "GitHub App installation is suspended or missing."
        repo.activation_checked_at = now
        await s.flush()
        return repo

    access = request.app.state.access(install, repo)
    try:
        reader = await GitHubBaseReader.at_branch(access, repo.default_branch or "main")
        raw_policy = await reader.read(".agents/policy.json")
        raw_env = await reader.read(".agents/environment.json")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 403, 404}:
            repo.activation_status = "app_access_lost"
            repo.activation_error = (
                f"GitHub App cannot read {repo.full_name} (HTTP {exc.response.status_code})."
            )
            repo.activation_checked_at = now
            await s.flush()
            return repo
        raise
    except Exception as exc:
        repo.activation_status = "app_access_lost"
        repo.activation_error = f"Could not reach repository: {type(exc).__name__}: {exc}"
        repo.activation_checked_at = now
        await s.flush()
        return repo

    if not raw_policy:
        # Check if an activation PR is open
        pr_url = None
        try:
            owner = repo.full_name.split("/", 1)[0]
            pulls = await access.get(
                "/pulls",
                params={"state": "open", "head": f"{owner}:repohive/setup-agents"},
                pull_requests="read",
            )
            if isinstance(pulls, list) and pulls:
                pr_url = pulls[0].get("html_url")
        except Exception:
            pr_url = None

        if pr_url:
            repo.activation_status = "activation_pr_open"
            repo.activation_pr_url = pr_url
            repo.activation_error = "Activation PR is open and awaiting merge on the default branch."
        elif repo.activation_pr_url:
            repo.activation_status = "not_merged"
            repo.activation_error = ".agents/policy.json is not on the default branch yet (setup PR not merged)."
        elif repo.enabled:
            repo.activation_status = "drifted"
            repo.activation_error = ".agents/policy.json is missing from the default branch."
        else:
            repo.activation_status = "not_activated"
            repo.activation_error = None
        repo.deployed_agents_json = {}
        repo.policy_summary_json = None
        repo.activation_checked_at = now
    else:
        try:
            parsed_policy = RepoPolicy.model_validate_json(raw_policy)
        except Exception as exc:
            repo.activation_status = "invalid_config"
            repo.activation_error = f"Invalid .agents/policy.json: {exc}"
            repo.deployed_agents_json = {}
            repo.activation_checked_at = now
        else:
            deployed = {
                ag: bool(cfg.enabled) for ag, cfg in parsed_policy.agents.items()
            }
            env_err: str | None = None
            env_image: str | None = None
            env_setup: list[str] = []
            if raw_env:
                try:
                    parsed_env = RepoEnvironment.model_validate_json(raw_env)
                    env_image = parsed_env.base_image
                    env_setup = list(parsed_env.setup_commands)
                except Exception as exc:
                    env_err = f"Invalid .agents/environment.json: {exc}"
            else:
                env_err = ".agents/environment.json is missing from the default branch."

            repo.deployed_agents_json = deployed
            repo.policy_summary_json = {
                "version": parsed_policy.version,
                "verify_commands": list(parsed_policy.verify.commands),
                "verify_setup": parsed_policy.verify.setup,
                "base_image": env_image,
                "setup_commands": env_setup,
            }
            if env_err:
                repo.activation_status = "drifted"
                repo.activation_error = env_err
            else:
                repo.activation_status = "active"
                repo.activation_error = None
            repo.activation_checked_at = now

    await s.flush()
    if (
        fire_alert
        and repo.activation_status in {"drifted", "invalid_config", "app_access_lost"}
        and prev_status != repo.activation_status
    ):
        secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
        try:
            await send_incident_alert(
                s,
                repo.tenant_id,
                "activation_drifted",
                f"Repository Activation {repo.activation_status.replace('_', ' ').title()}: {repo.full_name}",
                repo.activation_error or f"{repo.full_name} is in status {repo.activation_status}.",
                secret_key=secret_key,
            )
        except Exception:
            log.warning("repo_health.alert_failed", repo=repo.full_name)
    return repo
