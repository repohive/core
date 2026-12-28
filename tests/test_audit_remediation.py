from __future__ import annotations

import base64
import hashlib
import time
import xml.etree.ElementTree as ET
import zlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlparse
from uuid import UUID

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter
from repohive_api.security import sign_state
from repohive_api.settings import ApiSettings
from repohive_api.sso import (
    _build_authn_request_redirect,
    _build_sp_metadata_xml,
    validate_saml_response,
)
from repohive_db import AlertChannel
from repohive_db.alerts import deliver_alert_to_channel, validate_alert_webhook_url
from repohive_db.secrets import encrypt_secret


def _make_app(tmp_path, *, github_http_client=None, **overrides):
    defaults = dict(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/audit.db",
        temporal_host=None,
        dashboard_url="https://platform.repohive.test",
        api_public_url="https://api.repohive.test",
        self_hosted=False,
        repohive_env="test",
        enable_dev_endpoints=False,
        repohive_secret_key="audit-test-strong-secret-key-32-chars-minimum!",
    )
    defaults.update(overrides)
    return create_app(ApiSettings(**defaults), ApiDependencies(workflow_starter=MemoryStarter(), github_http_client=github_http_client))


def _gen_self_signed_cert():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.example.com")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return key, pem


def _build_signed_saml(
    key,
    *,
    issuer: str,
    sp_entity_id: str,
    email: str,
    assertion_id: str = "_assert_1",
    use_sha1: bool = False,
    include_conditions: bool = True,
    include_audience: bool = True,
    destination: str | None = None,
    recipient: str | None = None,
):
    now = datetime.now(UTC)
    nb = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    noa = (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    aud_xml = (
        f"<saml:AudienceRestriction><saml:Audience>{sp_entity_id}</saml:Audience></saml:AudienceRestriction>"
        if include_audience
        else ""
    )
    cond_xml = (
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{noa}">{aud_xml}</saml:Conditions>'
        if include_conditions
        else ""
    )
    rec_attr = f' Recipient="{recipient}"' if recipient else ""
    dest_attr = f' Destination="{destination}"' if destination else ""
    assertion_xml = (
        f'<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="{assertion_id}" '
        f'IssueInstant="{nb}" Version="2.0">'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        f"<saml:Subject>"
        f'<saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress">{email}</saml:NameID>'
        f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData NotOnOrAfter="{noa}"{rec_attr}/>'
        f"</saml:SubjectConfirmation>"
        f"</saml:Subject>"
        f"{cond_xml}"
        f"</saml:Assertion>"
    )
    assertion_el = ET.fromstring(assertion_xml)
    c14n_assertion = ET.canonicalize(ET.tostring(assertion_el, encoding="unicode")).encode("utf-8")
    digest_alg = (
        "http://www.w3.org/2000/09/xmldsig#sha1"
        if use_sha1
        else "http://www.w3.org/2001/04/xmlenc#sha256"
    )
    sig_alg = (
        "http://www.w3.org/2000/09/xmldsig#rsa-sha1"
        if use_sha1
        else "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
    )
    digest_bytes = (
        hashlib.sha1(c14n_assertion).digest() if use_sha1 else hashlib.sha256(c14n_assertion).digest()
    )
    digest_b64 = base64.b64encode(digest_bytes).decode("ascii")
    signed_info_xml = (
        '<ds:SignedInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
        '<ds:CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/>'
        f'<ds:SignatureMethod Algorithm="{sig_alg}"/>'
        f'<ds:Reference URI="#{assertion_id}">'
        f'<ds:DigestMethod Algorithm="{digest_alg}"/>'
        f"<ds:DigestValue>{digest_b64}</ds:DigestValue>"
        "</ds:Reference>"
        "</ds:SignedInfo>"
    )
    si_el = ET.fromstring(signed_info_xml)
    c14n_si = ET.canonicalize(ET.tostring(si_el, encoding="unicode")).encode("utf-8")
    sig_bytes = key.sign(
        c14n_si,
        padding.PKCS1v15(),
        hashes.SHA1() if use_sha1 else hashes.SHA256(),
    )
    sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
    sig_xml = (
        '<ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
        f"{signed_info_xml}"
        f"<ds:SignatureValue>{sig_b64}</ds:SignatureValue>"
        "</ds:Signature>"
    )
    resp_xml = (
        '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        f'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_resp_1" Version="2.0" '
        f'IssueInstant="{nb}"{dest_attr}>'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        '<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f"{assertion_xml.replace('</saml:Assertion>', sig_xml + '</saml:Assertion>')}"
        "</samlp:Response>"
    )
    return base64.b64encode(resp_xml.encode("utf-8")).decode("ascii")


# RH-02: Unverified signup cannot claim superadmin or pre-hijack GitHub OAuth
async def test_rh02_unverified_signup_blocked_from_admin_and_oauth_prehijack(tmp_path):
    def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "gho_test"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "victimgh", "name": "Victim", "email": None})
        if request.url.path == "/user/emails":
            return httpx.Response(
                200,
                json=[
                    {"email": "boss@example.com", "primary": True, "verified": True},
                ],
            )
        return httpx.Response(404)

    gh_client = httpx.AsyncClient(transport=httpx.MockTransport(gh_handler))
    app = _make_app(
        tmp_path,
        github_http_client=gh_client,
        admin_emails=["boss@example.com"],
        github_oauth_client_id="cid",
        github_oauth_client_secret="csec",
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="https://test", transport=httpx.ASGITransport(app=app)
        ) as api:
            # 1) Attacker signs up with admin email -> unverified -> NOT superadmin
            r = await api.post(
                "/api/v1/auth/signup",
                json={"email": "boss@example.com", "password": "password1234", "name": "Attacker"},
            )
            assert r.status_code == 201
            assert r.json()["is_admin"] is False
            assert (await api.get("/api/v1/admin/overview")).status_code == 403

            # 2) Victim tries GitHub OAuth with verified email -> refuses auto-linking to unverified password row (409)
            start = await api.get("/api/v1/auth/github/start", follow_redirects=False)
            assert start.status_code == 302
            state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
            cb = await api.get(
                "/api/v1/auth/github/callback",
                params={"code": "ok", "state": state},
                follow_redirects=False,
            )
            assert cb.status_code == 409


# RH-03: Removed workspace member loses session immediately and cannot re-login
async def test_rh03_removed_member_revoked_and_cannot_relogin(tmp_path):
    app = _make_app(tmp_path, enable_dev_endpoints=True)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(base_url="https://test", transport=transport) as owner:
            await owner.post(
                "/api/v1/auth/signup",
                json={"email": "owner@acme.test", "password": "password1234", "name": "Owner"},
            )
            await owner.post("/api/v1/billing/dev-switch-plan", json={"plan": "TEAM"})
            inv = await owner.post(
                "/api/v1/team/invites",
                json={"email": "member@acme.test", "role": "maintainer"},
            )
            assert inv.status_code == 201
            invite_token = inv.json()["invite_url"].rsplit("/", 1)[-1]

            async with httpx.AsyncClient(base_url="https://test", transport=transport) as member:
                ms = await member.post(
                    "/api/v1/auth/signup",
                    json={"email": "member@acme.test", "password": "password1234", "name": "Mem"},
                )
                member_uid = ms.json()["user"]["id"]
                acc = await member.post(f"/api/v1/team/invites/{invite_token}/accept")
                assert acc.status_code == 200
                assert (await member.get("/api/v1/auth/me")).status_code == 200

                # Owner removes member
                rem = await owner.delete(f"/api/v1/team/members/{member_uid}")
                assert rem.status_code == 204

                # Existing cookie is immediately invalid (401)
                assert (await member.get("/api/v1/auth/me")).status_code == 401
                assert (await member.get("/api/v1/runs")).status_code == 401

                # Fresh login cannot re-enter removed workspace (403)
                relogin = await member.post(
                    "/api/v1/auth/login",
                    json={"email": "member@acme.test", "password": "password1234"},
                )
                assert relogin.status_code == 403


# RH-04: Viewer role receives 403 across mutating API endpoints
async def test_rh04_viewer_forbidden_on_mutating_endpoints(tmp_path):
    app = _make_app(tmp_path, enable_dev_endpoints=True)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(base_url="https://test", transport=transport) as owner:
            await owner.post(
                "/api/v1/auth/signup",
                json={"email": "own@rbac.test", "password": "password1234", "name": "Owner"},
            )
            await owner.post("/api/v1/billing/dev-switch-plan", json={"plan": "ENTERPRISE"})
            inv = await owner.post(
                "/api/v1/team/invites",
                json={"email": "view@rbac.test", "role": "viewer"},
            )
            token = inv.json()["invite_url"].rsplit("/", 1)[-1]

            async with httpx.AsyncClient(base_url="https://test", transport=transport) as viewer:
                await viewer.post(
                    "/api/v1/auth/signup",
                    json={"email": "view@rbac.test", "password": "password1234", "name": "Viewer"},
                )
                assert (await viewer.post(f"/api/v1/team/invites/{token}/accept")).status_code == 200

                checks = [
                    ("PUT", "/api/v1/billing/provider-key", {"provider": "openai", "api_key": "sk-test"}),
                    ("DELETE", "/api/v1/billing/provider-key?provider=openai", None),
                    ("PUT", "/api/v1/settings/llm", {"default_model": "openai/gpt-4o"}),
                    ("POST", "/api/v1/controls/kill-switch", {"enabled": True, "reason": "test"}),
                    ("POST", "/api/v1/alerts/channels", {"provider": "slack", "name": "Ops", "webhook_url": "https://hooks.slack.com/services/T1/B1/X1"}),
                    ("PUT", "/api/v1/settings/sandbox-runner", {"driver": "docker"}),
                    ("POST", "/api/v1/billing/dev-switch-plan", {"plan": "FREE"}),
                    ("POST", "/api/v1/plans", {"title": "Test plan item"}),
                ]
                for method, path, body in checks:
                    resp = await viewer.request(method, path, json=body)
                    assert resp.status_code == 403, f"{method} {path} returned {resp.status_code}: {resp.text}"


# RH-05 & RH-16: SAML SHA-1 rejection, mandatory Conditions/Audience, replay protection, enforce_sso, XML escaping
async def test_rh05_and_rh16_saml_hardening_and_xml_escaping(tmp_path):
    key, pem = _gen_self_signed_cert()
    issuer = "https://idp.acme.test"
    sp = "https://api.repohive.test/api/v1/sso/metadata/acme"
    acs = "https://api.repohive.test/api/v1/sso/acs/acme"

    # RH-16: XML special characters (&) in IdP URL produce valid parseable XML
    url = _build_authn_request_redirect("https://idp.acme.test/sso?a=1&b=2", sp, acs)
    saml_req = parse_qs(urlparse(url).query)["SAMLRequest"][0]
    inflated = zlib.decompress(base64.b64decode(saml_req), -15).decode("utf-8")
    parsed_req = ET.fromstring(inflated)
    assert parsed_req.attrib["Destination"] == "https://idp.acme.test/sso?a=1&b=2"
    ET.fromstring(_build_sp_metadata_xml(sp + "?x=1&y=2", acs + "?a=1&b=2"))

    # RH-05: SHA-1 rejected
    sha1_resp = _build_signed_saml(key, issuer=issuer, sp_entity_id=sp, email="u@acme.test", use_sha1=True)
    with pytest.raises(Exception) as exc:
        validate_saml_response(sha1_resp, idp_entity_id=issuer, idp_x509_cert=pem, sp_entity_id=sp, allowed_domains=["acme.test"])
    assert "SHA-1" in str(exc.value)

    # RH-05: Missing Conditions rejected
    no_cond = _build_signed_saml(key, issuer=issuer, sp_entity_id=sp, email="u@acme.test", include_conditions=False)
    with pytest.raises(Exception) as exc2:
        validate_saml_response(no_cond, idp_entity_id=issuer, idp_x509_cert=pem, sp_entity_id=sp, allowed_domains=["acme.test"])
    assert "Conditions" in str(exc2.value)

    # RH-05: Missing Audience rejected
    no_aud = _build_signed_saml(key, issuer=issuer, sp_entity_id=sp, email="u@acme.test", include_audience=False)
    with pytest.raises(Exception) as exc3:
        validate_saml_response(no_aud, idp_entity_id=issuer, idp_x509_cert=pem, sp_entity_id=sp, allowed_domains=["acme.test"])
    assert "Audience" in str(exc3.value)

    # RH-05: Replay rejection & enforce_sso on /login
    app = _make_app(tmp_path, enable_dev_endpoints=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url="https://test", transport=httpx.ASGITransport(app=app)) as api:
            s_resp = await api.post(
                "/api/v1/auth/signup",
                json={"email": "admin@sso-enforced.test", "password": "password1234", "name": "Admin", "workspace_name": "acme"},
            )
            slug = s_resp.json()["tenant"]["slug"]
            await api.post("/api/v1/billing/dev-switch-plan", json={"plan": "ENTERPRISE"})
            cfg = await api.put(
                "/api/v1/sso/config",
                json={
                    "provider_name": "Okta",
                    "idp_entity_id": issuer,
                    "idp_sso_url": "https://idp.acme.test/sso",
                    "idp_x509_cert": pem,
                    "domains": ["sso-enforced.test"],
                    "enforce_sso": True,
                    "enabled": True,
                },
            )
            assert cfg.status_code == 200
            sp_id = cfg.json()["sp_entity_id"]
            acs_u = cfg.json()["acs_url"]

            # Password login is blocked when enforce_sso=True
            pw_login = await api.post(
                "/api/v1/auth/login",
                json={"email": "admin@sso-enforced.test", "password": "password1234"},
            )
            assert pw_login.status_code == 403

            # Valid SAML assertion works once, replay returns 401
            valid_b64 = _build_signed_saml(
                key,
                issuer=issuer,
                sp_entity_id=sp_id,
                email="alice@sso-enforced.test",
                assertion_id="_replay_test_1",
                destination=acs_u,
                recipient=acs_u,
            )
            first = await api.post(
                f"/api/v1/sso/acs/{slug}",
                content=urlencode({"SAMLResponse": valid_b64}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
            assert first.status_code == 303
            replay = await api.post(
                f"/api/v1/sso/acs/{slug}",
                content=urlencode({"SAMLResponse": valid_b64}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                follow_redirects=False,
            )
            assert replay.status_code == 401


# RH-06: Alert webhook SSRF allowlist & no response body reflection
async def test_rh06_alert_webhook_ssrf_and_no_body_reflection():
    for bad in [
        "https://127.0.0.1/services/T1/B1/X1",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example.com/services/T1/B1/X1",
        "http://hooks.slack.com/services/T1/B1/X1",
        "https://hooks.slack.com:8443/services/T1/B1/X1",
    ]:
        with pytest.raises(ValueError):
            validate_alert_webhook_url(bad, "slack", check_dns=False)

    assert validate_alert_webhook_url("https://hooks.slack.com/services/T1/B1/X1", "slack", check_dns=False)

    # Response body must NOT be reflected on HTTP error
    secret = "audit-test-strong-secret-key-32-chars-minimum!"
    tid = UUID(int=42)
    ch = AlertChannel(
        tenant_id=tid,
        provider="slack",
        name="Ops",
        webhook_url_encrypted=encrypt_secret(secret, tid, "alert_webhook_url", "https://hooks.slack.com/services/T1/B1/X1"),
        events=["run_failed"],
        enabled=True,
    )
    mock_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(500, text="INTERNAL_SECRET_BANNER_DO_NOT_LEAK")
        )
    )
    ok, err = await deliver_alert_to_channel(
        ch, secret_key=secret, event_type="run_failed", title="T", summary="S", http_client=mock_http
    )
    assert ok is False
    assert err == "Webhook returned HTTP 500"
    assert "INTERNAL_SECRET_BANNER" not in (err or "")


# RH-07: GitHub OAuth state requires HttpOnly cookie binding and non-expired exp
async def test_rh07_github_oauth_state_cookie_and_expiration(tmp_path):
    app = _make_app(
        tmp_path,
        github_oauth_client_id="cid",
        github_oauth_client_secret="csec",
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url="https://test", transport=httpx.ASGITransport(app=app)) as api:
            # Missing cookie -> 400
            fresh_state = sign_state(
                app.state.settings.repohive_secret_key.get_secret_value(),
                {"nonce": "abc", "exp": int(time.time()) + 300, "next": "/dashboard"},
            )
            r1 = await api.get("/api/v1/auth/github/callback", params={"code": "x", "state": fresh_state})
            assert r1.status_code == 400

            # Expired state -> 400
            expired_state = sign_state(
                app.state.settings.repohive_secret_key.get_secret_value(),
                {"nonce": "abc", "exp": int(time.time()) - 10, "next": "/dashboard"},
            )
            api.cookies.set("repohive_oauth_state", "abc")
            r2 = await api.get("/api/v1/auth/github/callback", params={"code": "x", "state": expired_state})
            assert r2.status_code == 400


# RH-09: Production startup fails on default secret key; dev endpoints disabled by default
async def test_rh09_production_secret_guard_and_dev_endpoints_disabled(tmp_path):
    with pytest.raises(ValueError, match="REPOHIVE_SECRET_KEY"):
        create_app(ApiSettings(repohive_env="production", temporal_host=None))

    app = _make_app(tmp_path, enable_dev_endpoints=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url="https://test", transport=httpx.ASGITransport(app=app)) as api:
            await api.post(
                "/api/v1/auth/signup",
                json={"email": "dev@test.com", "password": "password1234", "name": "Dev"},
            )
            assert (await api.post("/api/v1/billing/dev-switch-plan", json={"plan": "ENTERPRISE"})).status_code == 403
            assert (await api.post("/api/v1/controls/seed-demo")).status_code == 403


# RH-10, RH-11, RH-13: Rate limiting (429 + Retry-After), SSE poll_interval floor, security headers
async def test_rh10_rh11_rh13_rate_limit_sse_floor_and_security_headers(tmp_path):
    app = _make_app(tmp_path, rate_limit_auth_per_minute=3, enable_dev_endpoints=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url="https://test", transport=httpx.ASGITransport(app=app)) as api:
            # RH-13: Security headers on API responses
            h = await api.get("/api/v1/health")
            assert h.headers.get("x-content-type-options") == "nosniff"
            assert h.headers.get("x-frame-options") == "DENY"
            assert h.headers.get("referrer-policy") == "strict-origin-when-cross-origin"

            # RH-11: SSE poll_interval < 1.0 rejected with 422
            await api.post(
                "/api/v1/auth/signup",
                json={"email": "sse@test.com", "password": "password1234", "name": "SSE"},
            )
            await api.post("/api/v1/billing/dev-switch-plan", json={"plan": "PRO"})
            sse = await api.get("/api/v1/logs/stream?poll_interval=0.05&once=true")
            assert sse.status_code == 422

            # RH-10: Auth login rate limit returns 429 with Retry-After
            statuses = []
            for _ in range(4):
                r = await api.post(
                    "/api/v1/auth/login",
                    json={"email": "nobody@test.com", "password": "wrongpassword"},
                )
                statuses.append((r.status_code, r.headers.get("retry-after")))
            assert statuses[-1][0] == 429
            assert statuses[-1][1] is not None


# RH-12: 0008 backfill must read github_installations.github_id (the GitHub installation id).
# github_installations has no installation_id column; selecting it aborts the production migration.
def test_rh12_installation_route_backfill_uses_github_id():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "packages/db/migrations/versions/0008_audit_remediation.py"
    ).read_text()
    assert "SELECT github_id, tenant_id FROM github_installations" in migration
    assert "SELECT installation_id, tenant_id FROM github_installations" not in migration
