from __future__ import annotations

import base64
import hashlib
import xml.etree.ElementTree as ET
import zlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from repohive_api.app import create_app
from repohive_api.runtime import ApiDependencies, MemoryStarter
from repohive_api.schedules import compute_next_run_at, dispatch_due_schedules, parse_cron_expr
from repohive_api.settings import ApiSettings
from repohive_contracts.core import Plan
from repohive_db import GithubInstallation, Repository, ScheduledRun, Tenant
from repohive_db.alerts import build_discord_payload, build_slack_payload, send_incident_alert
from repohive_sandbox import DockerSandboxDriver, E2BSandboxDriver
from repohive_worker.main import resolve_tenant_runner
from repohive_worker.settings import WorkerSettings


def _make_app(tmp_path, *, starter: MemoryStarter | None = None):
    starter = starter or MemoryStarter()
    app = create_app(
        ApiSettings(
            database_url=f"sqlite+aiosqlite:///{tmp_path}/enterprise.db",
            temporal_host=None,
            dashboard_url="https://platform.repohive.test",
            api_public_url="https://api.repohive.test",
            self_hosted=False,
            repohive_env="development",
            seed_demo_data=False,
            github_webhook_secret="whsec_test_secret",
        ),
        ApiDependencies(workflow_starter=starter),
    )
    return app, starter


async def _signup_and_upgrade(
    app, client: httpx.AsyncClient, email: str, plan: Plan = Plan.ENTERPRISE
) -> tuple[UUID, str]:
    r = await client.post(
        "/api/v1/auth/signup",
        json={"email": email, "password": "password1234", "name": "Owner", "workspace_name": "Acme"},
    )
    assert r.status_code == 201, r.text
    me = (await client.get("/api/v1/auth/me")).json()
    ws_obj = me.get("workspace") or me.get("tenant") or me
    tid = UUID(ws_obj.get("id") or ws_obj["tenant_id"])
    slug = ws_obj.get("slug") or ws_obj["tenant_slug"]
    async with app.state.db.tenant_session(tid) as s:
        tenant = await s.get(Tenant, tid)
        assert tenant is not None
        tenant.plan = plan
    return tid, slug


def _generate_cert_and_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.acme.test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("utf-8")
    der_b64 = base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode("ascii")
    return key, pem, der_b64


def _build_signed_saml_response(
    *,
    key,
    cert_der_b64: str,
    idp_entity_id: str,
    sp_entity_id: str,
    email: str,
    display_name: str = "Jane Doe",
    expired: bool = False,
    sign: bool = True,
    tamper_after_sign: bool = False,
) -> str:
    now = datetime.now(UTC)
    not_before = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    not_on_or_after = (
        (now - timedelta(minutes=10)) if expired else (now + timedelta(minutes=10))
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    assertion_id = "_assert_12345"

    assertion_xml = (
        '<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        f'ID="{assertion_id}" Version="2.0" IssueInstant="{not_before}">'
        f"<saml:Issuer>{idp_entity_id}</saml:Issuer>"
        "<saml:Subject>"
        f"<saml:NameID>{email}</saml:NameID>"
        "</saml:Subject>"
        f'<saml:Conditions NotBefore="{not_before}" NotOnOrAfter="{not_on_or_after}">'
        "<saml:AudienceRestriction>"
        f"<saml:Audience>{sp_entity_id}</saml:Audience>"
        "</saml:AudienceRestriction>"
        "</saml:Conditions>"
        "<saml:AttributeStatement>"
        '<saml:Attribute Name="displayName">'
        f"<saml:AttributeValue>{display_name}</saml:AttributeValue>"
        "</saml:Attribute>"
        "</saml:AttributeStatement>"
        "</saml:Assertion>"
    )
    assertion_el = ET.fromstring(assertion_xml)

    if sign:
        c14n_assertion = ET.canonicalize(ET.tostring(assertion_el, encoding="unicode")).encode("utf-8")
        digest_b64 = base64.b64encode(hashlib.sha256(c14n_assertion).digest()).decode("ascii")
        signed_info_xml = (
            '<ds:SignedInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
            '<ds:CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/>'
            '<ds:SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"/>'
            f'<ds:Reference URI="#{assertion_id}">'
            '<ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/>'
            f"<ds:DigestValue>{digest_b64}</ds:DigestValue>"
            "</ds:Reference>"
            "</ds:SignedInfo>"
        )
        si_el = ET.fromstring(signed_info_xml)
        si_c14n = ET.canonicalize(ET.tostring(si_el, encoding="unicode")).encode("utf-8")
        sig_bytes = key.sign(si_c14n, padding.PKCS1v15(), hashes.SHA256())
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        sig_xml = (
            '<ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
            f"{signed_info_xml}"
            f"<ds:SignatureValue>{sig_b64}</ds:SignatureValue>"
            "<ds:KeyInfo><ds:X509Data>"
            f"<ds:X509Certificate>{cert_der_b64}</ds:X509Certificate>"
            "</ds:X509Data></ds:KeyInfo>"
            "</ds:Signature>"
        )
        assertion_el.append(ET.fromstring(sig_xml))

    if tamper_after_sign:
        nid = assertion_el.find(
            "{urn:oasis:names:tc:SAML:2.0:assertion}Subject/{urn:oasis:names:tc:SAML:2.0:assertion}NameID"
        )
        assert nid is not None
        nid.text = "attacker@acme.test"

    resp_xml = (
        '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_resp_1" Version="2.0">'
        f"<saml:Issuer>{idp_entity_id}</saml:Issuer>"
        '<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        f"{ET.tostring(assertion_el, encoding='unicode')}"
        "</samlp:Response>"
    )
    return base64.b64encode(resp_xml.encode("utf-8")).decode("ascii")


# ---------------------------------------------------------------------------
# 1. Slack & Discord Incident Alerts
# ---------------------------------------------------------------------------


def test_alert_payload_formatters():
    slack = build_slack_payload(
        "run_failed", "Fix Run Failed", "Tests failed on main", "https://platform.repohive.test/runs/1"
    )
    assert "blocks" in slack
    assert slack["blocks"][0]["type"] == "header"
    assert "[RepoHive]" in slack["text"]

    discord = build_discord_payload(
        "rollback_executed", "PR Rolled Back", "Closed PR #42", "https://github.com/acme/app/pull/42"
    )
    assert "embeds" in discord
    assert discord["embeds"][0]["title"] == "[RepoHive] PR Rolled Back"
    assert discord["embeds"][0]["url"] == "https://github.com/acme/app/pull/42"


async def test_alerts_crud_test_fire_and_dispatch(tmp_path):
    app, _ = _make_app(tmp_path)
    sent_payloads: list[tuple[str, dict]] = []

    class _MockHttp:
        def __init__(self, status_code: int = 200):
            self.status_code = status_code

        async def post(self, url, json=None, timeout=10.0):
            sent_payloads.append((url, json))
            return httpx.Response(self.status_code, text="ok" if self.status_code == 200 else "bad")

    async with app.router.lifespan_context(app):
        app.state.alerts_http = _MockHttp(200)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            # Free plan should be blocked
            tid, _ = await _signup_and_upgrade(app, client, "alerts@acme.test", Plan.FREE)
            blocked = await client.get("/api/v1/alerts/channels")
            assert blocked.status_code == 402

            # Upgrade to PRO -> allowed
            async with app.state.db.tenant_session(tid) as s:
                t = await s.get(Tenant, tid)
                assert t is not None
                t.plan = Plan.PRO

            created = await client.post(
                "/api/v1/alerts/channels",
                json={
                    "provider": "slack",
                    "name": "Engineering Incidents",
                    "webhook_url": "https://hooks.slack.com/services/T000/B000/SECRET123456",
                    "events": ["run_failed", "kill_switch_toggled"],
                    "enabled": True,
                },
            )
            assert created.status_code == 201, created.text
            body = created.json()
            assert "SECRET123456" not in body["webhook_url_masked"]
            assert body["webhook_url_masked"].startswith("https://hooks.slack.com/...")
            ch_id = body["id"]

            # Test-fire
            fired = await client.post(f"/api/v1/alerts/channels/{ch_id}/test")
            assert fired.status_code == 200, fired.text
            assert fired.json()["ok"] is True
            assert len(sent_payloads) == 1
            assert "blocks" in sent_payloads[0][1]

            # Patch to disable then re-enable
            patched = await client.patch(
                f"/api/v1/alerts/channels/{ch_id}",
                json={"name": "Eng Ops", "events": ["run_failed", "approval_required"]},
            )
            assert patched.status_code == 200
            assert patched.json()["name"] == "Eng Ops"

            # Direct send_incident_alert filters by event_type
            secret_key = app.state.settings.repohive_secret_key.get_secret_value()
            async with app.state.db.tenant_session(tid) as s:
                count_skip = await send_incident_alert(
                    s, tid, "rollback_executed", "T", "S", secret_key=secret_key, http_client=_MockHttp(200)
                )
                assert count_skip == 0
                count_hit = await send_incident_alert(
                    s, tid, "approval_required", "Need Approval", "PR ready", secret_key=secret_key, http_client=_MockHttp(200)
                )
                assert count_hit == 1

            # Delete
            deleted = await client.delete(f"/api/v1/alerts/channels/{ch_id}")
            assert deleted.status_code == 200
            listed = await client.get("/api/v1/alerts/channels")
            assert listed.json() == []


# ---------------------------------------------------------------------------
# 2. Scheduled Maintenance Windows / Cron Runs
# ---------------------------------------------------------------------------


def test_cron_validation_and_next_run_at():
    parse_cron_expr("0 2 * * 1")
    with pytest.raises(ValueError):
        parse_cron_expr("0 2 * *")
    with pytest.raises(ValueError):
        parse_cron_expr("75 * * * *")

    base = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    nxt = compute_next_run_at("30 12 * * *", "UTC", after_dt=base)
    assert nxt == datetime(2026, 12, 28, 12, 30, tzinfo=UTC)

    # Asia/Kolkata is UTC+5:30; 09:00 IST on Dec 29 is 03:30 UTC on Dec 29
    nxt_ist = compute_next_run_at("0 9 * * *", "Asia/Kolkata", after_dt=base)
    assert nxt_ist == datetime(2026, 12, 29, 3, 30, tzinfo=UTC)


async def test_schedules_crud_manual_trigger_and_due_dispatch(tmp_path):
    app, starter = _make_app(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            tid, _ = await _signup_and_upgrade(app, client, "sched@acme.test", Plan.ENTERPRISE)
            async with app.state.db.tenant_session(tid) as s:
                inst = GithubInstallation(tenant_id=tid, github_id=101, account_login="acme", permissions={})
                s.add(inst)
                await s.flush()
                repo = Repository(
                    tenant_id=tid,
                    installation_id=inst.id,
                    github_id=202,
                    full_name="acme/api",
                    default_branch="main",
                    is_private=False,
                    enabled=True,
                )
                s.add(repo)
                await s.flush()
                repo_id = repo.id

            # Invalid cron rejected
            bad = await client.post(
                "/api/v1/schedules",
                json={
                    "repo_id": str(repo_id),
                    "agent": "bump_deps",
                    "name": "Bad Cron",
                    "cron_expr": "not a cron",
                },
            )
            assert bad.status_code == 422

            # Create valid schedule
            created = await client.post(
                "/api/v1/schedules",
                json={
                    "repo_id": str(repo_id),
                    "agent": "bump_deps",
                    "name": "Weekly Dependency Bump",
                    "cron_expr": "0 3 * * 1",
                    "timezone": "UTC",
                    "enabled": True,
                },
            )
            assert created.status_code == 201, created.text
            sched_id = created.json()["id"]
            assert created.json()["next_run_at"] is not None

            # Manual trigger
            trig = await client.post(f"/api/v1/schedules/{sched_id}/trigger")
            assert trig.status_code == 200, trig.text
            assert trig.json()["status"] == "queued"
            assert len(starter.runs) == 1

            # Force schedule due and dispatch via dispatch_due_schedules
            past = datetime.now(UTC) - timedelta(minutes=5)
            async with app.state.db.tenant_session(tid) as s:
                row = await s.get(ScheduledRun, UUID(sched_id))
                assert row is not None
                row.next_run_at = past

            dispatched = await dispatch_due_schedules(app)
            assert dispatched == 1
            assert len(starter.runs) == 2

            # Patch + Delete
            upd = await client.patch(f"/api/v1/schedules/{sched_id}", json={"enabled": False})
            assert upd.status_code == 200
            assert upd.json()["enabled"] is False
            assert upd.json()["next_run_at"] is None

            dele = await client.delete(f"/api/v1/schedules/{sched_id}")
            assert dele.status_code == 200


# ---------------------------------------------------------------------------
# 3. Per-Tenant Custom Sandbox Drivers / Runners
# ---------------------------------------------------------------------------


async def test_custom_sandbox_runner_crud_and_worker_resolution(tmp_path):
    app, _ = _make_app(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            tid, _ = await _signup_and_upgrade(app, client, "runner@acme.test", Plan.ENTERPRISE)

            # Default unconfigured
            init = await client.get("/api/v1/settings/sandbox-runner")
            assert init.status_code == 200
            assert init.json()["driver"] == "docker"
            assert init.json()["enabled"] is False

            # Enabling E2B without api_key fails validation
            bad = await client.put(
                "/api/v1/settings/sandbox-runner",
                json={"driver": "e2b", "config_json": {"template": "repohive-tpl"}, "enabled": True},
            )
            assert bad.status_code == 422

            # Save valid E2B config with secret
            saved = await client.put(
                "/api/v1/settings/sandbox-runner",
                json={
                    "driver": "e2b",
                    "config_json": {"template": "repohive-tpl", "timeout_seconds": 600},
                    "secrets": {"api_key": "e2b_secret_key_xyz"},
                    "enabled": True,
                },
            )
            assert saved.status_code == 200, saved.text
            body = saved.json()
            assert body["has_secret"] is True
            assert body["secret_keys"] == ["api_key"]
            assert "e2b_secret_key_xyz" not in str(body)

            # Test validation endpoint
            tested = await client.post("/api/v1/settings/sandbox-runner/test")
            assert tested.status_code == 200
            assert tested.json()["ok"] is True

            # Worker resolution picks tenant E2B runner
            ws = WorkerSettings(
                database_url=app.state.settings.database_url,
                sandbox_driver="docker",
                repohive_secret_key=app.state.settings.repohive_secret_key,
            )
            resolved = await resolve_tenant_runner(app.state.db, ws, tid)
            assert isinstance(resolved, E2BSandboxDriver)
            assert resolved.api_key == "e2b_secret_key_xyz"

            # Disabling falls back to global docker driver
            await client.put(
                "/api/v1/settings/sandbox-runner",
                json={"driver": "e2b", "config_json": {"template": "repohive-tpl"}, "enabled": False},
            )
            fallback = await resolve_tenant_runner(app.state.db, ws, tid)
            assert isinstance(fallback, DockerSandboxDriver)


# ---------------------------------------------------------------------------
# 4. SAML SSO & SCIM v2 Provisioning
# ---------------------------------------------------------------------------


async def test_saml_sso_and_scim_v2_end_to_end(tmp_path):
    app, _ = _make_app(tmp_path)
    key, cert_pem, cert_der_b64 = _generate_cert_and_key()
    wrong_key, _, wrong_der_b64 = _generate_cert_and_key()

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://test", follow_redirects=False
        ) as client:
            tid, slug = await _signup_and_upgrade(app, client, "owner@acme.test", Plan.ENTERPRISE)

            # Configure SAML SSO
            put_res = await client.put(
                "/api/v1/sso/config",
                json={
                    "provider_name": "Okta",
                    "idp_entity_id": "https://idp.acme.test/entity",
                    "idp_sso_url": "https://idp.acme.test/sso/saml",
                    "idp_x509_cert": cert_pem,
                    "domains": ["acme.test"],
                    "enforce_sso": False,
                    "enabled": True,
                },
            )
            assert put_res.status_code == 200, put_res.text
            cfg = put_res.json()
            sp_entity_id = cfg["sp_entity_id"]
            assert f"/api/v1/sso/metadata/{slug}" in cfg["sp_metadata_url"]
            assert f"/api/v1/sso/acs/{slug}" in cfg["acs_url"]

            # SP Metadata XML
            meta = await client.get(f"/api/v1/sso/metadata/{slug}")
            assert meta.status_code == 200
            assert "EntityDescriptor" in meta.text
            assert f"/api/v1/sso/acs/{slug}" in meta.text

            # Start SSO redirect -> AuthnRequest
            start = await client.get("/api/v1/sso/start", params={"email": "jane@acme.test"})
            assert start.status_code == 302
            loc = start.headers["location"]
            assert loc.startswith("https://idp.acme.test/sso/saml?")
            qs = parse_qs(urlsplit(loc).query)
            saml_req_xml = zlib.decompress(base64.b64decode(qs["SAMLRequest"][0]), -15).decode()
            assert "AuthnRequest" in saml_req_xml
            assert sp_entity_id in saml_req_xml

            # ACS: reject unsigned response
            unsigned = _build_signed_saml_response(
                key=key,
                cert_der_b64=cert_der_b64,
                idp_entity_id="https://idp.acme.test/entity",
                sp_entity_id=sp_entity_id,
                email="jane@acme.test",
                sign=False,
            )
            r_unsigned = await client.post(
                f"/api/v1/sso/acs/{slug}", data={"SAMLResponse": unsigned}
            )
            assert r_unsigned.status_code == 401

            # ACS: reject wrong cert
            wrong_cert_resp = _build_signed_saml_response(
                key=wrong_key,
                cert_der_b64=wrong_der_b64,
                idp_entity_id="https://idp.acme.test/entity",
                sp_entity_id=sp_entity_id,
                email="jane@acme.test",
            )
            r_wrong = await client.post(
                f"/api/v1/sso/acs/{slug}", data={"SAMLResponse": wrong_cert_resp}
            )
            assert r_wrong.status_code == 401

            # ACS: reject tampered assertion
            tampered = _build_signed_saml_response(
                key=key,
                cert_der_b64=cert_der_b64,
                idp_entity_id="https://idp.acme.test/entity",
                sp_entity_id=sp_entity_id,
                email="jane@acme.test",
                tamper_after_sign=True,
            )
            r_tampered = await client.post(
                f"/api/v1/sso/acs/{slug}", data={"SAMLResponse": tampered}
            )
            assert r_tampered.status_code == 401

            # ACS: reject wrong issuer
            bad_issuer = _build_signed_saml_response(
                key=key,
                cert_der_b64=cert_der_b64,
                idp_entity_id="https://evil.test/entity",
                sp_entity_id=sp_entity_id,
                email="jane@acme.test",
            )
            r_issuer = await client.post(
                f"/api/v1/sso/acs/{slug}", data={"SAMLResponse": bad_issuer}
            )
            assert r_issuer.status_code == 401

            # ACS: reject expired assertion
            expired = _build_signed_saml_response(
                key=key,
                cert_der_b64=cert_der_b64,
                idp_entity_id="https://idp.acme.test/entity",
                sp_entity_id=sp_entity_id,
                email="jane@acme.test",
                expired=True,
            )
            r_exp = await client.post(f"/api/v1/sso/acs/{slug}", data={"SAMLResponse": expired})
            assert r_exp.status_code == 401

            # ACS: accept valid signed response -> sets session cookie & redirects to /dashboard
            valid = _build_signed_saml_response(
                key=key,
                cert_der_b64=cert_der_b64,
                idp_entity_id="https://idp.acme.test/entity",
                sp_entity_id=sp_entity_id,
                email="jane@acme.test",
                display_name="Jane Doe",
            )
            r_ok = await client.post(f"/api/v1/sso/acs/{slug}", data={"SAMLResponse": valid})
            assert r_ok.status_code == 303, r_ok.text
            assert r_ok.headers["location"].endswith("/dashboard")
            assert "repohive_session=" in (r_ok.headers.get("set-cookie") or "")

            # Re-login as owner to manage SCIM tokens (ACS overwrote client cookie with Jane)
            await client.post(
                "/api/v1/auth/login",
                json={"email": "owner@acme.test", "password": "password1234"},
            )
            tok_res = await client.post("/api/v1/sso/scim-tokens", json={"name": "Okta SCIM"})
            assert tok_res.status_code == 201, tok_res.text
            scim_token = tok_res.json()["token"]
            tok_id = tok_res.json()["id"]
            headers = {"Authorization": f"Bearer {scim_token}"}

            # SCIM v2: POST /Users
            scim_create = await client.post(
                "/api/v1/scim/v2/Users",
                headers=headers,
                json={"userName": "bob@acme.test", "displayName": "Bob Builder"},
            )
            assert scim_create.status_code == 201, scim_create.text
            bob_id = scim_create.json()["id"]

            # SCIM v2: GET /Users with filter
            scim_list = await client.get(
                "/api/v1/scim/v2/Users",
                headers=headers,
                params={"filter": 'userName eq "bob@acme.test"'},
            )
            assert scim_list.status_code == 200
            assert scim_list.json()["totalResults"] == 1

            # SCIM v2: GET /Users/{id}
            scim_get = await client.get(f"/api/v1/scim/v2/Users/{bob_id}", headers=headers)
            assert scim_get.status_code == 200
            assert scim_get.json()["displayName"] == "Bob Builder"

            # SCIM v2: PATCH /Users/{id} (active=false deprovisions)
            scim_patch = await client.patch(
                f"/api/v1/scim/v2/Users/{bob_id}",
                headers=headers,
                json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
            )
            assert scim_patch.status_code == 200
            assert scim_patch.json()["active"] is False

            # Now GET returns 404
            scim_gone = await client.get(f"/api/v1/scim/v2/Users/{bob_id}", headers=headers)
            assert scim_gone.status_code == 404

            # Re-create and DELETE
            scim_re = await client.post(
                "/api/v1/scim/v2/Users",
                headers=headers,
                json={"userName": "carol@acme.test", "displayName": "Carol"},
            )
            carol_id = scim_re.json()["id"]
            scim_del = await client.delete(f"/api/v1/scim/v2/Users/{carol_id}", headers=headers)
            assert scim_del.status_code == 204

            # Revoke SCIM token -> 401
            rev = await client.delete(f"/api/v1/sso/scim-tokens/{tok_id}")
            assert rev.status_code == 200
            scim_revoked = await client.get("/api/v1/scim/v2/Users", headers=headers)
            assert scim_revoked.status_code == 401
