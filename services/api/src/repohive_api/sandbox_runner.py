from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from repohive_billing import FeatureKey
from repohive_contracts.core import Contract
from repohive_db import SandboxRunnerConfig
from repohive_db.secrets import decrypt_secret, encrypt_secret

from .control_plane import _actor_info, record_audit_log, require_feature
from .runtime import Session, require_owner, scoped, workspace_access

router = APIRouter(
    prefix="/api/v1/settings/sandbox-runner",
    dependencies=[
        Depends(workspace_access),
        require_feature(FeatureKey.GOV_CUSTOM_SANDBOX_DRIVER),
    ],
    tags=["sandbox-runner"],
)

SandboxDriverType = Literal["docker", "ecs", "e2b"]


class SandboxRunnerConfigDTO(Contract):
    id: UUID | None = None
    driver: SandboxDriverType = "docker"
    config_json: dict[str, Any] = Field(default_factory=dict)
    has_secret: bool = False
    secret_keys: list[str] = Field(default_factory=list)
    enabled: bool = False
    last_validated_at: datetime | None = None
    last_validation_status: str | None = None
    last_validation_error: str | None = None
    updated_at: datetime | None = None


class UpdateSandboxRunnerInput(Contract):
    driver: SandboxDriverType
    config_json: dict[str, Any] = Field(default_factory=dict)
    secrets: dict[str, str] | None = None
    enabled: bool = False


class SandboxRunnerTestResultDTO(Contract):
    ok: bool
    driver: SandboxDriverType
    status: str
    message: str
    validated_at: datetime


def validate_runner_config(
    driver: str, config_json: dict[str, Any], secrets: dict[str, str]
) -> tuple[bool, str]:
    if driver == "docker":
        image = str(config_json.get("default_image") or "repohive/sandbox:latest").strip()
        if not image:
            return False, "Docker default_image cannot be empty"
        mem = config_json.get("memory_mb")
        if mem is not None and (not isinstance(mem, int) or mem < 256 or mem > 65536):
            return False, "Docker memory_mb must be an integer between 256 and 65536"
        return True, f"Docker runner config valid (image: {image})"

    if driver == "ecs":
        cluster = str(config_json.get("cluster") or "").strip()
        subnets = config_json.get("subnets")
        task_def = str(config_json.get("task_definition") or "").strip()
        sg = str(config_json.get("security_group") or "").strip()
        missing = []
        if not cluster:
            missing.append("cluster")
        if not isinstance(subnets, list) or not [x for x in subnets if str(x).strip()]:
            missing.append("subnets")
        if not task_def:
            missing.append("task_definition")
        if not sg:
            missing.append("security_group")
        if missing:
            return False, f"ECS runner missing required fields: {', '.join(missing)}"
        return True, f"ECS Fargate runner config valid (cluster: {cluster})"

    if driver == "e2b":
        template = str(config_json.get("template") or "").strip()
        api_key = str(secrets.get("api_key") or "").strip()
        if not template:
            return False, "E2B runner requires 'template' in config_json"
        if not api_key:
            return False, "E2B runner requires 'api_key' secret"
        timeout = config_json.get("timeout_seconds")
        if timeout is not None and (not isinstance(timeout, int) or timeout < 30 or timeout > 3600):
            return False, "E2B timeout_seconds must be between 30 and 3600"
        return True, f"E2B runner config valid (template: {template})"

    return False, f"Unsupported sandbox driver: {driver}"


def _decrypt_secrets(secret_key: str, tenant_id: UUID, row: SandboxRunnerConfig | None) -> dict[str, str]:
    if row is None or not row.secret_config_encrypted:
        return {}
    raw = decrypt_secret(
        secret_key, tenant_id, "sandbox_runner_secrets", row.secret_config_encrypted
    )
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return {str(k): str(v) for k, v in parsed.items() if v} if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _to_dto(row: SandboxRunnerConfig | None, secret_key: str, tenant_id: UUID) -> SandboxRunnerConfigDTO:
    if row is None:
        return SandboxRunnerConfigDTO()
    secrets = _decrypt_secrets(secret_key, tenant_id, row)
    return SandboxRunnerConfigDTO(
        id=row.id,
        driver=row.driver,  # type: ignore[arg-type]
        config_json=dict(row.config_json or {}),
        has_secret=bool(secrets),
        secret_keys=sorted(secrets.keys()),
        enabled=row.enabled,
        last_validated_at=row.last_validated_at,
        last_validation_status=row.last_validation_status,
        last_validation_error=row.last_validation_error,
        updated_at=row.updated_at,
    )


@router.get("", response_model=SandboxRunnerConfigDTO)
async def get_sandbox_runner_config(request: Request, s: Session):
    tid = s.info["tenant_id"]
    secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
    row = await s.scalar(scoped(s, SandboxRunnerConfig))
    return _to_dto(row, secret_key, tid)


@router.put("", response_model=SandboxRunnerConfigDTO, dependencies=[require_owner])
async def put_sandbox_runner_config(
    data: UpdateSandboxRunnerInput, request: Request, s: Session
):
    tid = s.info["tenant_id"]
    secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
    row = await s.scalar(scoped(s, SandboxRunnerConfig))
    existing_secrets = _decrypt_secrets(secret_key, tid, row)

    merged_secrets = dict(existing_secrets)
    if data.secrets is not None:
        for k, v in data.secrets.items():
            cleaned = (v or "").strip()
            if cleaned:
                merged_secrets[k] = cleaned
            elif k in merged_secrets and v == "":
                merged_secrets.pop(k, None)

    if data.enabled:
        ok, msg = validate_runner_config(data.driver, data.config_json, merged_secrets)
        if not ok:
            raise HTTPException(422, msg)

    encrypted = (
        encrypt_secret(secret_key, tid, "sandbox_runner_secrets", json.dumps(merged_secrets))
        if merged_secrets
        else None
    )

    if row is None:
        row = SandboxRunnerConfig(
            tenant_id=tid,
            driver=data.driver,
            config_json=dict(data.config_json),
            secret_config_encrypted=encrypted,
            enabled=data.enabled,
        )
        s.add(row)
    else:
        row.driver = data.driver
        row.config_json = dict(data.config_json)
        row.secret_config_encrypted = encrypted
        row.enabled = data.enabled

    await s.flush()
    await s.refresh(row)
    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="settings.sandbox_runner_updated",
        resource_type="sandbox_runner",
        resource_id=str(row.id),
        summary=f"Updated custom sandbox runner ({row.driver}, enabled={row.enabled})",
        metadata={"driver": row.driver, "enabled": row.enabled},
    )
    return _to_dto(row, secret_key, tid)


@router.post("/test", response_model=SandboxRunnerTestResultDTO, dependencies=[require_owner])
async def test_sandbox_runner_config(request: Request, s: Session):
    tid = s.info["tenant_id"]
    secret_key = request.app.state.settings.repohive_secret_key.get_secret_value()
    row = await s.scalar(scoped(s, SandboxRunnerConfig))
    if row is None:
        raise HTTPException(404, "No custom sandbox runner configured yet")

    secrets = _decrypt_secrets(secret_key, tid, row)
    ok, message = validate_runner_config(row.driver, dict(row.config_json or {}), secrets)
    now = datetime.now(UTC)
    row.last_validated_at = now
    row.last_validation_status = "ok" if ok else "error"
    row.last_validation_error = None if ok else message
    await s.flush()
    return SandboxRunnerTestResultDTO(
        ok=ok,
        driver=row.driver,  # type: ignore[arg-type]
        status=row.last_validation_status,
        message=message,
        validated_at=now,
    )
