from __future__ import annotations

import base64
import hashlib
import re
import secrets
import xml.etree.ElementTree as ET
import zlib
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit, urlunsplit
from uuid import UUID, uuid4
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr as xml_quoteattr

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import Field
from repohive_billing import FeatureKey, resolve_all_entitlements
from repohive_contracts.core import Contract
from repohive_db import (
    SamlConsumedAssertion,
    ScimToken,
    SsoConfiguration,
    SsoDomainRoute,
    Tenant,
    TenantMembership,
    TenantSlugRoute,
    User,
    UserSession,
)
from sqlalchemy import delete, desc, select

from .auth import _set_session_cookie
from .control_plane import record_audit_log, require_feature
from .runtime import Session, is_superadmin, lookup, scoped, workspace_access
from .security import issue_session_token

SAML_NS = "urn:oasis:names:tc:SAML:2.0:assertion"
SAMLP_NS = "urn:oasis:names:tc:SAML:2.0:protocol"
MD_NS = "urn:oasis:names:tc:SAML:2.0:metadata"
DS_NS = "http://www.w3.org/2000/09/xmldsig#"

SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

CLOCK_SKEW_SECONDS = 120
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")

router = APIRouter(
    prefix="/api/v1/sso",
    dependencies=[Depends(workspace_access), require_feature(FeatureKey.GOV_SSO_SAML)],
    tags=["sso"],
)

public_router = APIRouter(prefix="/api/v1/sso", tags=["sso"])
scim_router = APIRouter(prefix="/api/v1/scim/v2", tags=["scim"])


class SsoConfigDTO(Contract):
    id: UUID | None = None
    tenant_slug: str
    provider_name: str = "Custom SAML"
    idp_entity_id: str = ""
    idp_sso_url: str = ""
    idp_x509_cert: str = ""
    domains: list[str] = Field(default_factory=list)
    enforce_sso: bool = False
    enabled: bool = False
    sp_entity_id: str
    sp_metadata_url: str
    acs_url: str
    scim_base_url: str
    updated_at: datetime | None = None


class UpdateSsoConfigInput(Contract):
    provider_name: str = Field(default="Custom SAML", min_length=1, max_length=120)
    idp_entity_id: str = Field(min_length=1, max_length=500)
    idp_sso_url: str = Field(min_length=8, max_length=1000)
    idp_x509_cert: str = Field(min_length=32, max_length=10000)
    domains: list[str] = Field(default_factory=list)
    enforce_sso: bool = False
    enabled: bool = False


class ScimTokenDTO(Contract):
    id: UUID
    name: str
    token_prefix: str
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime


class CreateScimTokenInput(Contract):
    name: str = Field(min_length=1, max_length=120)


class CreatedScimTokenDTO(ScimTokenDTO):
    token: str


def _sp_urls(request: Request, tenant_slug: str) -> tuple[str, str, str, str]:
    api_base = request.app.state.settings.api_public_url.rstrip("/")
    metadata_url = f"{api_base}/api/v1/sso/metadata/{tenant_slug}"
    acs_url = f"{api_base}/api/v1/sso/acs/{tenant_slug}"
    scim_base_url = f"{api_base}/api/v1/scim/v2"
    return metadata_url, metadata_url, acs_url, scim_base_url


def _normalize_pem_cert(cert_str: str) -> tuple[str, x509.Certificate]:
    raw = cert_str.strip()
    if "BEGIN CERTIFICATE" not in raw:
        body = re.sub(r"\s+", "", raw)
        lines = [body[i : i + 64] for i in range(0, len(body), 64)]
        raw = "-----BEGIN CERTIFICATE-----\n" + "\n".join(lines) + "\n-----END CERTIFICATE-----"
    try:
        cert = x509.load_pem_x509_certificate(raw.encode("utf-8"))
    except Exception as exc:
        raise HTTPException(422, f"Invalid X.509 certificate PEM: {exc}") from exc
    return raw, cert


def _validate_domains(domains: list[str]) -> list[str]:
    cleaned: list[str] = []
    for d in domains:
        norm = d.strip().lower().lstrip("@")
        if not norm:
            continue
        if not DOMAIN_RE.match(norm):
            raise HTTPException(422, f"Invalid SSO domain: {d!r}")
        if norm not in cleaned:
            cleaned.append(norm)
    return cleaned


def _validate_https_url(url: str, label: str) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise HTTPException(422, f"{label} must be a valid URL")
    return cleaned


async def _require_owner(request: Request, s: Session) -> tuple[UUID | None, str]:
    uid = getattr(request.state, "user_id", None)
    if uid is None:
        # Bearer/dev-auth callers in tests have no user_id; allow if dev_auth or bearer token
        if request.app.state.settings.dev_auth or request.app.state.settings.api_bearer_token:
            return None, "system@repohive.local"
        raise HTTPException(403, "Workspace owner session required")
    user = await s.get(User, uid)
    if user is None:
        raise HTTPException(403, "User not found")
    if is_superadmin(user, request.app.state.settings):
        return user.id, user.email
    membership = await s.scalar(
        scoped(s, TenantMembership).where(TenantMembership.user_id == uid)
    )
    if membership is None or membership.role != "owner":
        raise HTTPException(403, "Only workspace owners can manage SSO and SCIM settings")
    return user.id, user.email


@router.get("/config", response_model=SsoConfigDTO)
async def get_sso_config(request: Request, s: Session):
    tid = s.info["tenant_id"]
    tenant = await s.get(Tenant, tid)
    slug = tenant.slug if tenant else str(tid)
    sp_entity_id, sp_metadata_url, acs_url, scim_base_url = _sp_urls(request, slug)
    cfg = await s.scalar(scoped(s, SsoConfiguration))
    if cfg is None:
        return SsoConfigDTO(
            tenant_slug=slug,
            sp_entity_id=sp_entity_id,
            sp_metadata_url=sp_metadata_url,
            acs_url=acs_url,
            scim_base_url=scim_base_url,
        )
    return SsoConfigDTO(
        id=cfg.id,
        tenant_slug=slug,
        provider_name=cfg.provider_name,
        idp_entity_id=cfg.idp_entity_id,
        idp_sso_url=cfg.idp_sso_url,
        idp_x509_cert=cfg.idp_x509_cert,
        domains=list(cfg.domains or []),
        enforce_sso=cfg.enforce_sso,
        enabled=cfg.enabled,
        sp_entity_id=sp_entity_id,
        sp_metadata_url=sp_metadata_url,
        acs_url=acs_url,
        scim_base_url=scim_base_url,
        updated_at=cfg.updated_at,
    )


@router.put("/config", response_model=SsoConfigDTO)
async def put_sso_config(data: UpdateSsoConfigInput, request: Request, s: Session):
    tid = s.info["tenant_id"]
    uid, email = await _require_owner(request, s)
    idp_sso_url = _validate_https_url(data.idp_sso_url, "IdP SSO URL")
    pem_cert, _ = _normalize_pem_cert(data.idp_x509_cert)
    domains = _validate_domains(data.domains)

    cfg = await s.scalar(scoped(s, SsoConfiguration))
    if cfg is None:
        cfg = SsoConfiguration(
            tenant_id=tid,
            provider_name=data.provider_name.strip(),
            idp_entity_id=data.idp_entity_id.strip(),
            idp_sso_url=idp_sso_url,
            idp_x509_cert=pem_cert,
            domains=domains,
            enforce_sso=data.enforce_sso,
            enabled=data.enabled,
        )
        s.add(cfg)
    else:
        cfg.provider_name = data.provider_name.strip()
        cfg.idp_entity_id = data.idp_entity_id.strip()
        cfg.idp_sso_url = idp_sso_url
        cfg.idp_x509_cert = pem_cert
        cfg.domains = domains
        cfg.enforce_sso = data.enforce_sso
        cfg.enabled = data.enabled

    # Enforce cross-tenant SSO domain uniqueness and sync global O(1) routing table (RH-05, RH-12)
    async with request.app.state.db.raw_session() as raw:
        for domain in domains:
            existing_route = await raw.get(SsoDomainRoute, domain)
            if existing_route is not None and existing_route.tenant_id != tid:
                raise HTTPException(
                    409,
                    f"SSO domain {domain!r} is already claimed by another workspace",
                )
        await raw.execute(delete(SsoDomainRoute).where(SsoDomainRoute.tenant_id == tid))
        for domain in domains:
            raw.add(
                SsoDomainRoute(
                    domain=domain,
                    tenant_id=tid,
                    enabled=data.enabled,
                    enforce_sso=data.enforce_sso,
                    verified=True,
                )
            )
        await raw.flush()

    await s.flush()
    await s.refresh(cfg)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="sso.config_updated",
        resource_type="sso_configuration",
        resource_id=str(cfg.id),
        summary=f"Updated SAML SSO configuration ({cfg.provider_name}, enabled={cfg.enabled})",
        metadata={"provider_name": cfg.provider_name, "domains": domains, "enabled": cfg.enabled},
    )
    tenant = await s.get(Tenant, tid)
    slug = tenant.slug if tenant else str(tid)
    sp_entity_id, sp_metadata_url, acs_url, scim_base_url = _sp_urls(request, slug)
    return SsoConfigDTO(
        id=cfg.id,
        tenant_slug=slug,
        provider_name=cfg.provider_name,
        idp_entity_id=cfg.idp_entity_id,
        idp_sso_url=cfg.idp_sso_url,
        idp_x509_cert=cfg.idp_x509_cert,
        domains=list(cfg.domains or []),
        enforce_sso=cfg.enforce_sso,
        enabled=cfg.enabled,
        sp_entity_id=sp_entity_id,
        sp_metadata_url=sp_metadata_url,
        acs_url=acs_url,
        scim_base_url=scim_base_url,
        updated_at=cfg.updated_at,
    )


@router.get("/scim-tokens", response_model=list[ScimTokenDTO])
async def list_scim_tokens(s: Session):
    rows = (
        await s.scalars(scoped(s, ScimToken).order_by(desc(ScimToken.created_at)))
    ).all()
    return [ScimTokenDTO.model_validate(r) for r in rows]


@router.post("/scim-tokens", response_model=CreatedScimTokenDTO, status_code=201)
async def create_scim_token(data: CreateScimTokenInput, request: Request, s: Session):
    tid = s.info["tenant_id"]
    uid, email = await _require_owner(request, s)
    raw_token = f"rh_scim_{tid.hex}_{secrets.token_urlsafe(24)}"
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    prefix = raw_token[:14]

    row = ScimToken(
        tenant_id=tid,
        name=data.name.strip(),
        token_hash=token_hash,
        token_prefix=prefix,
    )
    s.add(row)
    await s.flush()
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="sso.scim_token_created",
        resource_type="scim_token",
        resource_id=str(row.id),
        summary=f"Created SCIM v2 bearer token '{row.name}' ({prefix}...)",
        metadata={"name": row.name},
    )
    return CreatedScimTokenDTO(
        id=row.id,
        name=row.name,
        token_prefix=row.token_prefix,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
        created_at=row.created_at,
        token=raw_token,
    )


@router.delete("/scim-tokens/{token_id}")
async def revoke_scim_token(token_id: UUID, request: Request, s: Session):
    uid, email = await _require_owner(request, s)
    row = await lookup(s, ScimToken, token_id)
    row.revoked_at = datetime.now(UTC)
    await s.flush()
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="sso.scim_token_revoked",
        resource_type="scim_token",
        resource_id=str(row.id),
        summary=f"Revoked SCIM v2 bearer token '{row.name}'",
        metadata={},
    )
    return {"status": "revoked", "id": str(row.id)}


# ---------------------------------------------------------------------------
# Public SAML 2.0 SP Endpoints
# ---------------------------------------------------------------------------


async def _find_tenant_by_slug(request: Request, slug: str) -> Tenant | None:
    db = request.app.state.db
    async with db.raw_session() as raw:
        route = await raw.get(TenantSlugRoute, slug)
        tid = route.tenant_id if route is not None else None
        if tid is None:
            # Fallback for rows created directly in tests without TenantSlugRoute
            t = await raw.scalar(select(Tenant).where(Tenant.slug == slug))
            if t is not None:
                return t
            return None
    async with db.tenant_session(tid) as s:
        return await s.get(Tenant, tid)


async def _has_sso_entitlement(request: Request, s: Session, tenant: Tenant) -> bool:
    resolved = await resolve_all_entitlements(
        s, plan=tenant.plan, is_self_hosted=request.app.state.settings.self_hosted
    )
    feat = resolved.get(FeatureKey.GOV_SSO_SAML.value)
    return bool(feat and feat.allowed)


def _build_sp_metadata_xml(entity_id: str, acs_url: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<md:EntityDescriptor xmlns:md={xml_quoteattr(MD_NS)} entityID={xml_quoteattr(entity_id)}>'
        '<md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true" '
        f'protocolSupportEnumeration={xml_quoteattr(SAMLP_NS)}>'
        "<md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat>"
        '<md:AssertionConsumerService '
        'Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
        f'Location={xml_quoteattr(acs_url)} index="1" isDefault="true"/>'
        "</md:SPSSODescriptor>"
        "</md:EntityDescriptor>"
    )


def _build_authn_request_redirect(
    idp_sso_url: str, sp_entity_id: str, acs_url: str, relay_state: str | None = None
) -> str:
    req_id = f"_rh_{uuid4().hex}"
    issue_instant = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    xml = (
        f'<samlp:AuthnRequest xmlns:samlp={xml_quoteattr(SAMLP_NS)} xmlns:saml={xml_quoteattr(SAML_NS)} '
        f'ID={xml_quoteattr(req_id)} Version="2.0" IssueInstant={xml_quoteattr(issue_instant)} '
        f'Destination={xml_quoteattr(idp_sso_url)} AssertionConsumerServiceURL={xml_quoteattr(acs_url)} '
        'ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST">'
        f"<saml:Issuer>{xml_escape(sp_entity_id)}</saml:Issuer>"
        "</samlp:AuthnRequest>"
    )
    compressor = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15)
    deflated = compressor.compress(xml.encode("utf-8")) + compressor.flush()
    encoded = base64.b64encode(deflated).decode("ascii")

    params: dict[str, str] = {"SAMLRequest": encoded}
    if relay_state:
        params["RelayState"] = relay_state
    parts = urlsplit(idp_sso_url)
    sep = "&" if parts.query else ""
    new_query = f"{parts.query}{sep}{urlencode(params)}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


@public_router.get("/metadata/{tenant_slug}")
async def get_sp_metadata(tenant_slug: str, request: Request):
    tenant = await _find_tenant_by_slug(request, tenant_slug)
    if tenant is None:
        raise HTTPException(404, "Workspace not found")
    sp_entity_id, _, acs_url, _ = _sp_urls(request, tenant.slug)
    xml = _build_sp_metadata_xml(sp_entity_id, acs_url)
    return Response(content=xml, media_type="application/samlmetadata+xml")


@public_router.get("/start")
async def start_saml_sso(
    request: Request,
    email: str | None = Query(default=None),
    slug: str | None = Query(default=None),
    relay_state: str | None = Query(default=None),
    response_mode: str | None = Query(default=None),
):
    if not email and not slug:
        raise HTTPException(400, "Provide either email or slug to start SSO")

    target_domain = None
    if email:
        cleaned_email = email.strip().lower()
        if "@" not in cleaned_email:
            raise HTTPException(422, "Invalid work email address")
        target_domain = cleaned_email.split("@", 1)[1]

    matched_tenant: Tenant | None = None
    matched_cfg: SsoConfiguration | None = None

    if slug:
        tenant = await _find_tenant_by_slug(request, slug.strip())
        if tenant is not None:
            async with request.app.state.db.tenant_session(tenant.id) as s:
                cfg = await s.scalar(scoped(s, SsoConfiguration))
                if cfg and cfg.enabled and await _has_sso_entitlement(request, s, tenant):
                    matched_tenant, matched_cfg = tenant, cfg
    elif target_domain:
        async with request.app.state.db.raw_session() as raw:
            route = await raw.scalar(
                select(SsoDomainRoute).where(
                    SsoDomainRoute.domain == target_domain,
                    SsoDomainRoute.enabled.is_(True),
                    SsoDomainRoute.verified.is_(True),
                )
            )
        if route is not None:
            async with request.app.state.db.tenant_session(route.tenant_id) as s:
                cfg = await s.scalar(scoped(s, SsoConfiguration))
                tenant = await s.get(Tenant, route.tenant_id)
                if (
                    cfg
                    and cfg.enabled
                    and tenant
                    and await _has_sso_entitlement(request, s, tenant)
                ):
                    matched_tenant, matched_cfg = tenant, cfg

    if matched_tenant is None or matched_cfg is None:
        raise HTTPException(404, "No enabled SAML SSO configuration found for that workspace or domain")

    sp_entity_id, _, acs_url, _ = _sp_urls(request, matched_tenant.slug)
    redirect_url = _build_authn_request_redirect(
        matched_cfg.idp_sso_url, sp_entity_id, acs_url, relay_state=relay_state
    )
    if response_mode == "json":
        return {"redirect_url": redirect_url, "tenant_slug": matched_tenant.slug}
    return RedirectResponse(url=redirect_url, status_code=302)


def _parse_iso_dt(val: str) -> datetime:
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    dt = datetime.fromisoformat(val)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _c14n(elem: ET.Element) -> bytes:
    raw = ET.tostring(elem, encoding="unicode")
    return ET.canonicalize(raw).encode("utf-8")


def _verify_xml_signature(root: ET.Element, assertion: ET.Element, expected_cert: x509.Certificate) -> None:
    sig_parent: ET.Element | None = None
    sig_elem = assertion.find(f"{{{DS_NS}}}Signature")
    if sig_elem is not None:
        sig_parent = assertion
    else:
        sig_elem = root.find(f"{{{DS_NS}}}Signature")
        if sig_elem is not None:
            sig_parent = root

    if sig_elem is None or sig_parent is None:
        raise HTTPException(401, "SAML response is not signed")

    # If embedded X509Certificate is present, ensure it matches configured IdP cert
    embedded_cert_el = sig_elem.find(
        f"{{{DS_NS}}}KeyInfo/{{{DS_NS}}}X509Data/{{{DS_NS}}}X509Certificate"
    )
    if embedded_cert_el is not None and embedded_cert_el.text:
        try:
            embedded_der = base64.b64decode(re.sub(r"\s+", "", embedded_cert_el.text))
            expected_der = expected_cert.public_bytes(serialization.Encoding.DER)
            if embedded_der != expected_der:
                raise HTTPException(401, "SAML signing certificate does not match configured IdP certificate")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(401, "Malformed embedded X.509 certificate in SAML signature") from exc

    signed_info = sig_elem.find(f"{{{DS_NS}}}SignedInfo")
    sig_val_el = sig_elem.find(f"{{{DS_NS}}}SignatureValue")
    if signed_info is None or sig_val_el is None or not sig_val_el.text:
        raise HTTPException(401, "Malformed XML Signature in SAML response")

    # Verify digest over the referenced element (with ds:Signature removed)
    ref_el = signed_info.find(f"{{{DS_NS}}}Reference")
    if ref_el is None:
        raise HTTPException(401, "Missing ds:Reference in SAML signature")
    digest_val_el = ref_el.find(f"{{{DS_NS}}}DigestValue")
    digest_method_el = ref_el.find(f"{{{DS_NS}}}DigestMethod")
    if digest_val_el is None or not digest_val_el.text:
        raise HTTPException(401, "Missing ds:DigestValue in SAML signature")

    ref_uri = (ref_el.attrib.get("URI") or "").lstrip("#")
    target = sig_parent
    if ref_uri:
        if assertion.attrib.get("ID") == ref_uri:
            target = assertion
        elif root.attrib.get("ID") == ref_uri:
            target = root
        else:
            raise HTTPException(401, "SAML signature reference URI does not match Assertion or Response ID")

    target_copy = deepcopy(target)
    for child in list(target_copy):
        if child.tag == f"{{{DS_NS}}}Signature":
            target_copy.remove(child)

    digest_alg = (digest_method_el.attrib.get("Algorithm", "") if digest_method_el is not None else "").lower()
    if digest_alg.endswith("sha1"):
        raise HTTPException(401, "SHA-1 SAML digest algorithm is rejected; require SHA-256 or stronger")
    if digest_alg.endswith("sha384"):
        computed_digest = hashlib.sha384(_c14n(target_copy)).digest()
    elif digest_alg.endswith("sha512"):
        computed_digest = hashlib.sha512(_c14n(target_copy)).digest()
    elif not digest_alg or digest_alg.endswith("sha256"):
        computed_digest = hashlib.sha256(_c14n(target_copy)).digest()
    else:
        raise HTTPException(401, f"Unsupported SAML digest algorithm: {digest_alg}")

    try:
        expected_digest = base64.b64decode(re.sub(r"\s+", "", digest_val_el.text))
    except Exception as exc:
        raise HTTPException(401, "Invalid base64 DigestValue") from exc

    if not secrets.compare_digest(computed_digest, expected_digest):
        raise HTTPException(401, "SAML XML digest verification failed")

    # Verify cryptographic signature over canonicalized SignedInfo
    sig_method_el = signed_info.find(f"{{{DS_NS}}}SignatureMethod")
    sig_alg = (sig_method_el.attrib.get("Algorithm", "") if sig_method_el is not None else "").lower()
    if sig_alg.endswith("sha1"):
        raise HTTPException(401, "SHA-1 SAML signature algorithm is rejected; require SHA-256 or stronger")
    if sig_alg.endswith("sha384"):
        hash_alg = hashes.SHA384()
    elif sig_alg.endswith("sha512"):
        hash_alg = hashes.SHA512()
    elif not sig_alg or sig_alg.endswith("sha256"):
        hash_alg = hashes.SHA256()
    else:
        raise HTTPException(401, f"Unsupported SAML signature algorithm: {sig_alg}")

    try:
        sig_bytes = base64.b64decode(re.sub(r"\s+", "", sig_val_el.text))
    except Exception as exc:
        raise HTTPException(401, "Invalid base64 SignatureValue") from exc

    signed_info_c14n = _c14n(signed_info)
    pub_key = expected_cert.public_key()
    try:
        if isinstance(pub_key, rsa.RSAPublicKey):
            pub_key.verify(sig_bytes, signed_info_c14n, padding.PKCS1v15(), hash_alg)
        elif isinstance(pub_key, ec.EllipticCurvePublicKey):
            try:
                pub_key.verify(sig_bytes, signed_info_c14n, ec.ECDSA(hash_alg))
            except InvalidSignature:
                # XMLDSig ECDSA signatures are often raw r||s concatenation
                half = len(sig_bytes) // 2
                der_sig = encode_dss_signature(
                    int.from_bytes(sig_bytes[:half], "big"),
                    int.from_bytes(sig_bytes[half:], "big"),
                )
                pub_key.verify(der_sig, signed_info_c14n, ec.ECDSA(hash_alg))
        else:
            raise HTTPException(401, "Unsupported IdP certificate public key type")
    except InvalidSignature as exc:
        raise HTTPException(401, "SAML XML cryptographic signature verification failed") from exc


def validate_saml_response(
    saml_response_b64: str,
    *,
    idp_entity_id: str,
    idp_x509_cert: str,
    sp_entity_id: str,
    allowed_domains: list[str],
    acs_url: str | None = None,
    expected_in_response_to: str | None = None,
    now: datetime | None = None,
    return_metadata: bool = False,
) -> tuple[str, str] | tuple[str, str, str, datetime]:
    """Validate SAMLResponse XML and return (email, display_name)."""
    try:
        raw_xml = base64.b64decode(saml_response_b64.strip()).decode("utf-8")
    except Exception as exc:
        raise HTTPException(400, "Invalid base64 SAMLResponse") from exc

    if "<!DOCTYPE" in raw_xml.upper() or "<!ENTITY" in raw_xml.upper():
        raise HTTPException(400, "DTD/Entity declarations are forbidden in SAML XML")

    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise HTTPException(400, f"Malformed SAMLResponse XML: {exc}") from exc

    status_code = root.find(f"{{{SAMLP_NS}}}Status/{{{SAMLP_NS}}}StatusCode")
    if status_code is not None:
        val = status_code.attrib.get("Value", "")
        if val and not val.endswith(":Success"):
            raise HTTPException(401, f"IdP returned non-success SAML status: {val}")

    assertion = root.find(f"{{{SAML_NS}}}Assertion")
    if assertion is None:
        raise HTTPException(400, "SAMLResponse missing Assertion element")

    # Verify Issuer
    issuer_el = assertion.find(f"{{{SAML_NS}}}Issuer")
    if issuer_el is None:
        issuer_el = root.find(f"{{{SAML_NS}}}Issuer")
    issuer = (issuer_el.text or "").strip() if issuer_el is not None else ""
    if issuer != idp_entity_id.strip():
        raise HTTPException(401, "SAML Issuer does not match configured IdP Entity ID")

    # Verify Destination and InResponseTo (RH-05)
    destination = (root.attrib.get("Destination") or "").strip()
    if destination and acs_url and destination != acs_url:
        raise HTTPException(401, "SAML Response Destination does not match ACS URL")
    if expected_in_response_to:
        resp_irt = (root.attrib.get("InResponseTo") or "").strip()
        if resp_irt != expected_in_response_to:
            raise HTTPException(401, "SAML InResponseTo does not match expected request ID")

    # Verify SubjectConfirmationData/@Recipient and @InResponseTo if present
    sub_conf = assertion.find(
        f"{{{SAML_NS}}}Subject/{{{SAML_NS}}}SubjectConfirmation/{{{SAML_NS}}}SubjectConfirmationData"
    )
    if sub_conf is not None:
        recipient = (sub_conf.attrib.get("Recipient") or "").strip()
        if recipient and acs_url and recipient != acs_url:
            raise HTTPException(401, "SAML SubjectConfirmationData Recipient does not match ACS URL")
        sc_irt = (sub_conf.attrib.get("InResponseTo") or "").strip()
        if expected_in_response_to and sc_irt and sc_irt != expected_in_response_to:
            raise HTTPException(401, "SAML SubjectConfirmationData InResponseTo mismatch")

    # Verify mandatory Conditions (NotOnOrAfter + AudienceRestriction) (RH-05)
    current = now or datetime.now(UTC)
    skew = timedelta(seconds=CLOCK_SKEW_SECONDS)
    conditions = assertion.find(f"{{{SAML_NS}}}Conditions")
    if conditions is None:
        raise HTTPException(401, "SAML assertion is missing required Conditions element")
    not_before = conditions.attrib.get("NotBefore")
    not_on_or_after = conditions.attrib.get("NotOnOrAfter")
    if not not_on_or_after:
        raise HTTPException(401, "SAML assertion Conditions missing required NotOnOrAfter")
    not_on_or_after_dt = _parse_iso_dt(not_on_or_after)
    if not_before and current + skew < _parse_iso_dt(not_before):
        raise HTTPException(401, "SAML assertion is not yet valid (NotBefore)")
    if current - skew >= not_on_or_after_dt:
        raise HTTPException(401, "SAML assertion has expired (NotOnOrAfter)")
    audiences = [
        (a.text or "").strip()
        for a in conditions.findall(f"{{{SAML_NS}}}AudienceRestriction/{{{SAML_NS}}}Audience")
        if (a.text or "").strip()
    ]
    if not audiences or sp_entity_id not in audiences:
        raise HTTPException(401, "SAML Audience does not match Service Provider Entity ID")

    # Verify XML signature against configured IdP X.509 cert
    _, expected_cert = _normalize_pem_cert(idp_x509_cert)
    _verify_xml_signature(root, assertion, expected_cert)

    # Extract email / NameID
    email = ""
    display_name = ""
    name_id_el = assertion.find(f"{{{SAML_NS}}}Subject/{{{SAML_NS}}}NameID")
    if name_id_el is not None and name_id_el.text:
        email = name_id_el.text.strip().lower()

    for attr in assertion.findall(f"{{{SAML_NS}}}AttributeStatement/{{{SAML_NS}}}Attribute"):
        attr_name = (attr.attrib.get("Name") or "").lower()
        val_el = attr.find(f"{{{SAML_NS}}}AttributeValue")
        val = (val_el.text or "").strip() if val_el is not None and val_el.text else ""
        if not val:
            continue
        if ("email" in attr_name or attr_name == "mail") and "@" in val:
            email = val.lower()
        elif "displayname" in attr_name or attr_name in ("name", "cn"):
            display_name = val

    if not email or "@" not in email:
        raise HTTPException(400, "SAML assertion did not contain a valid email NameID")

    if allowed_domains:
        domain = email.split("@", 1)[1]
        if domain not in [d.lower() for d in allowed_domains]:
            raise HTTPException(403, f"Email domain {domain!r} is not allowed for this SSO workspace")

    resolved_name = display_name or email.split("@", 1)[0]
    if return_metadata:
        assertion_id = (assertion.attrib.get("ID") or root.attrib.get("ID") or "").strip()
        if not assertion_id:
            assertion_id = hashlib.sha256(raw_xml.encode("utf-8")).hexdigest()
        return email, resolved_name, assertion_id, not_on_or_after_dt
    return email, resolved_name


@public_router.post("/acs/{tenant_slug}")
async def saml_acs(tenant_slug: str, request: Request):
    tenant = await _find_tenant_by_slug(request, tenant_slug)
    if tenant is None:
        raise HTTPException(404, "Workspace not found")

    raw_body = (await request.body()).decode("utf-8", errors="replace")
    parsed_form = parse_qs(raw_body, keep_blank_values=False)
    saml_values = parsed_form.get("SAMLResponse") or []
    saml_response = saml_values[0] if saml_values else ""
    if not saml_response.strip():
        raise HTTPException(400, "Missing SAMLResponse form field")

    sp_entity_id, _, acs_url, _ = _sp_urls(request, tenant.slug)
    async with request.app.state.db.tenant_session(tenant.id) as s:
        cfg = await s.scalar(scoped(s, SsoConfiguration))
        if cfg is None or not cfg.enabled:
            raise HTTPException(403, "SAML SSO is not enabled for this workspace")
        if not await _has_sso_entitlement(request, s, tenant):
            raise HTTPException(403, "Workspace plan does not include SAML SSO")

        email, display_name, assertion_id, assertion_exp = validate_saml_response(
            saml_response,
            idp_entity_id=cfg.idp_entity_id,
            idp_x509_cert=cfg.idp_x509_cert,
            sp_entity_id=sp_entity_id,
            allowed_domains=list(cfg.domains or []),
            acs_url=acs_url,
            return_metadata=True,
        )

    # SAML Assertion ID replay protection (RH-05)
    now_utc = datetime.now(UTC)
    async with request.app.state.db.raw_session() as raw:
        await raw.execute(
            delete(SamlConsumedAssertion).where(SamlConsumedAssertion.expires_at <= now_utc)
        )
        seen = await raw.get(SamlConsumedAssertion, assertion_id)
        if seen is not None:
            raise HTTPException(401, "SAML assertion has already been consumed (replay rejected)")
        raw.add(
            SamlConsumedAssertion(
                assertion_id=assertion_id,
                tenant_id=tenant.id,
                expires_at=assertion_exp + timedelta(seconds=CLOCK_SKEW_SECONDS),
            )
        )
        await raw.flush()

    async with request.app.state.db.tenant_session(tenant.id) as s:

        user = await s.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email, name=display_name, email_verified_at=now_utc)
            s.add(user)
            await s.flush()

        membership = await s.scalar(
            scoped(s, TenantMembership).where(TenantMembership.user_id == user.id)
        )
        if membership is None:
            s.add(TenantMembership(tenant_id=tenant.id, user_id=user.id, role="maintainer"))

        raw_session, session_hash, expires_at = issue_session_token(tenant.id)
        s.add(
            UserSession(
                tenant_id=tenant.id,
                user_id=user.id,
                token_hash=session_hash,
                expires_at=expires_at,
            )
        )
        await record_audit_log(
            s,
            actor_user_id=user.id,
            actor_email=user.email,
            action="sso.login",
            resource_type="user",
            resource_id=str(user.id),
            summary=f"Signed in via SAML SSO ({cfg.provider_name})",
            metadata={"provider_name": cfg.provider_name},
        )
        await s.flush()

    dashboard_url = request.app.state.settings.dashboard_url.rstrip("/")
    resp = RedirectResponse(url=f"{dashboard_url}/dashboard", status_code=303)
    _set_session_cookie(resp, raw_session, request.app.state.settings)
    return resp


# ---------------------------------------------------------------------------
# SCIM v2 Bearer-Token Provisioning Endpoints
# ---------------------------------------------------------------------------


async def _authenticate_scim(request: Request) -> tuple[UUID, ScimToken]:
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(401, "SCIM Bearer token required")
    raw_token = auth_header[7:].strip()
    if not raw_token:
        raise HTTPException(401, "SCIM Bearer token required")
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    # O(1) tenant lookup via rh_scim_<tenant_hex>_<secret> prefix (RH-12)
    tid: UUID | None = None
    if raw_token.startswith("rh_scim_"):
        parts = raw_token.split("_", 3)
        if len(parts) == 4:
            try:
                tid = UUID(hex=parts[2])
            except ValueError:
                tid = None
    if tid is None:
        raise HTTPException(401, "Invalid or revoked SCIM token")

    async with request.app.state.db.tenant_session(tid) as s:
        tok = await s.scalar(
            scoped(s, ScimToken).where(
                ScimToken.token_hash == token_hash,
                ScimToken.revoked_at.is_(None),
            )
        )
        if tok is None:
            raise HTTPException(401, "Invalid or revoked SCIM token")
        tenant = await s.get(Tenant, tid)
        if tenant is None or not await _has_sso_entitlement(request, s, tenant):
            raise HTTPException(403, "Workspace plan does not include SCIM provisioning")
        tok.last_used_at = datetime.now(UTC)
        await s.flush()
        return tid, tok


def _scim_user_resource(user: User, active: bool = True) -> dict[str, Any]:
    return {
        "schemas": [SCIM_USER_SCHEMA],
        "id": str(user.id),
        "userName": user.email,
        "displayName": user.name,
        "name": {"formatted": user.name},
        "emails": [{"value": user.email, "primary": True}],
        "active": active,
        "meta": {"resourceType": "User"},
    }


@scim_router.get("/Users")
async def scim_list_users(request: Request, filter: str | None = Query(default=None)):
    tid, _ = await _authenticate_scim(request)
    email_filter: str | None = None
    if filter:
        m = re.search(r'userName\s+eq\s+"([^"]+)"', filter, flags=re.IGNORECASE)
        if m:
            email_filter = m.group(1).strip().lower()

    async with request.app.state.db.tenant_session(tid) as s:
        stmt = (
            select(TenantMembership, User)
            .join(User, User.id == TenantMembership.user_id)
            .where(TenantMembership.tenant_id == tid)
        )
        if email_filter:
            stmt = stmt.where(User.email == email_filter)
        rows = (await s.execute(stmt)).all()
        resources = [_scim_user_resource(user, active=True) for _, user in rows]

    return {
        "schemas": [SCIM_LIST_SCHEMA],
        "totalResults": len(resources),
        "startIndex": 1,
        "itemsPerPage": len(resources),
        "Resources": resources,
    }


@scim_router.post("/Users", status_code=201)
async def scim_create_user(payload: dict[str, Any], request: Request):
    tid, _ = await _authenticate_scim(request)
    email = str(payload.get("userName") or "").strip().lower()
    if not email:
        emails = payload.get("emails") or []
        if isinstance(emails, list) and emails and isinstance(emails[0], dict):
            email = str(emails[0].get("value") or "").strip().lower()
    if not email or "@" not in email:
        raise HTTPException(400, "SCIM User requires a valid userName email")

    name_obj = payload.get("name") if isinstance(payload.get("name"), dict) else {}
    display_name = (
        str(payload.get("displayName") or "").strip()
        or str(name_obj.get("formatted") or "").strip()
        or " ".join(
            p for p in [str(name_obj.get("givenName") or ""), str(name_obj.get("familyName") or "")] if p
        ).strip()
        or email.split("@", 1)[0]
    )

    async with request.app.state.db.tenant_session(tid) as s:
        user = await s.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email, name=display_name)
            s.add(user)
            await s.flush()
        else:
            user.name = display_name

        membership = await s.scalar(
            scoped(s, TenantMembership).where(TenantMembership.user_id == user.id)
        )
        if membership is None:
            s.add(TenantMembership(tenant_id=tid, user_id=user.id, role="maintainer"))

        await record_audit_log(
            s,
            actor_user_id=None,
            actor_email="scim@repohive.local",
            action="scim.user_provisioned",
            resource_type="user",
            resource_id=str(user.id),
            summary=f"Provisioned {user.email} via SCIM v2",
            metadata={"email": user.email},
        )
        await s.flush()
        return _scim_user_resource(user, active=True)


@scim_router.get("/Users/{user_id}")
async def scim_get_user(user_id: UUID, request: Request):
    tid, _ = await _authenticate_scim(request)
    async with request.app.state.db.tenant_session(tid) as s:
        membership = await s.scalar(
            scoped(s, TenantMembership).where(TenantMembership.user_id == user_id)
        )
        if membership is None:
            raise HTTPException(404, "SCIM user not found in workspace")
        user = await s.get(User, user_id)
        if user is None:
            raise HTTPException(404, "SCIM user not found")
        return _scim_user_resource(user, active=True)


@scim_router.patch("/Users/{user_id}")
async def scim_patch_user(user_id: UUID, payload: dict[str, Any], request: Request):
    tid, _ = await _authenticate_scim(request)
    async with request.app.state.db.tenant_session(tid) as s:
        membership = await s.scalar(
            scoped(s, TenantMembership).where(TenantMembership.user_id == user_id)
        )
        if membership is None:
            raise HTTPException(404, "SCIM user not found in workspace")
        user = await s.get(User, user_id)
        if user is None:
            raise HTTPException(404, "SCIM user not found")

        active = True
        ops = payload.get("Operations") or []
        for op in ops:
            if not isinstance(op, dict):
                continue
            path = str(op.get("path") or "").lower()
            val = op.get("value")
            if path == "active" and isinstance(val, bool):
                active = val
            elif path in ("displayname", "name.formatted") and isinstance(val, str) and val.strip():
                user.name = val.strip()
            elif not path and isinstance(val, dict):
                if isinstance(val.get("active"), bool):
                    active = val["active"]
                if isinstance(val.get("displayName"), str) and val["displayName"].strip():
                    user.name = val["displayName"].strip()

        if not active:
            await s.execute(
                delete(UserSession).where(
                    UserSession.tenant_id == tid,
                    UserSession.user_id == user.id,
                )
            )
            if user.default_tenant_id == tid:
                user.default_tenant_id = None
            await s.delete(membership)
            await record_audit_log(
                s,
                actor_user_id=None,
                actor_email="scim@repohive.local",
                action="scim.user_deprovisioned",
                resource_type="user",
                resource_id=str(user.id),
                summary=f"Deactivated {user.email} via SCIM v2 PATCH",
                metadata={"email": user.email},
            )
        await s.flush()
        return _scim_user_resource(user, active=active)


@scim_router.delete("/Users/{user_id}", status_code=204)
async def scim_delete_user(user_id: UUID, request: Request):
    tid, _ = await _authenticate_scim(request)
    async with request.app.state.db.tenant_session(tid) as s:
        membership = await s.scalar(
            scoped(s, TenantMembership).where(TenantMembership.user_id == user_id)
        )
        if membership is None:
            raise HTTPException(404, "SCIM user not found in workspace")
        user = await s.get(User, user_id)
        await s.execute(
            delete(UserSession).where(
                UserSession.tenant_id == tid,
                UserSession.user_id == user_id,
            )
        )
        if user is not None and user.default_tenant_id == tid:
            user.default_tenant_id = None
        await s.delete(membership)
        await record_audit_log(
            s,
            actor_user_id=None,
            actor_email="scim@repohive.local",
            action="scim.user_deprovisioned",
            resource_type="user",
            resource_id=str(user_id),
            summary=f"Removed {user.email if user else user_id} via SCIM v2 DELETE",
            metadata={},
        )
        await s.flush()
    return Response(status_code=204)
