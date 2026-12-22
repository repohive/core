import asyncio
from uuid import UUID, uuid5

import pytest
from conftest import ACTOR, BASE, HEAD, INSTALL, ISSUE, PULL, REPO
from repohive_db import Repository

EVENT = {"sender": ACTOR, "installation": {"id": 7}, "repository": REPO}
COMMENT = {"id": 1, "user": ACTOR, "body": "/fix", "author_association": "MEMBER"}


@pytest.mark.parametrize("signature", [None, False])
async def test_webhook_auth_before_parsing(platform, signature):
    assert (await platform.hook("issues", {}, signature=signature)).status_code == 401
    assert (await platform.hook("issues", {})).status_code == 422


async def test_installation_lifecycle(platform):
    repo = await platform.install()
    assert not repo["enabled"]
    assert (await platform.client.get("/api/v1/installations")).json()[0]["github_id"] == 7
    event = dict(
        sender=ACTOR,
        installation=INSTALL,
        action="added",
        repositories_added=[dict(REPO, id=10)],
        repositories_removed=[],
    )
    await platform.hook("installation_repositories", event)
    assert len((await platform.client.get("/api/v1/repos")).json()) == 2
    await platform.register()
    await platform.hook(
        "installation_repositories",
        dict(event, action="removed", repositories_removed=[REPO], repositories_added=[]),
    )
    assert not any(r["enabled"] for r in (await platform.client.get("/api/v1/repos")).json())
    await platform.hook("installation", dict(sender=ACTOR, installation=INSTALL, action="suspend"))
    assert (await platform.client.get("/api/v1/installations")).json()[0]["suspended_at"]


@pytest.mark.parametrize(
    ("name", "fields", "agent"),
    [
        ("issues", dict(action="opened", issue=ISSUE), "triage"),
        ("issues", dict(action="labeled", issue=ISSUE, label={"name": "fix: run"}), "fix"),
        ("issue_comment", dict(action="created", comment=COMMENT, issue=ISSUE), "fix"),
        (
            "issue_comment",
            dict(
                action="created",
                comment=dict(COMMENT, body="/review"),
                issue=dict(ISSUE, pull_request={}),
            ),
            "review",
        ),
        ("pull_request", dict(action="opened", pull_request=PULL, number=3), "review"),
        (
            "pull_request_review",
            dict(
                action="submitted",
                pull_request=PULL,
                number=3,
                review=dict(COMMENT, state="approved", commit_id=HEAD),
            ),
            "review",
        ),
        (
            "push",
            dict(ref="refs/heads/topic", before=BASE, after=HEAD, deleted=False, forced=False),
            "review",
        ),
    ],
)
async def test_registered_trigger(platform, name, fields, agent):
    assert (await platform.hook(name, EVENT | fields)).json()["status"] == "ignored"
    repo = await platform.register()
    response = await platform.hook(name, EVENT | fields, delivery="same")
    assert response.status_code == 200, response.text
    run_id = response.json()["run_id"]
    run = (await platform.client.get("/api/v1/runs/" + run_id)).json()
    assert run["id"] == str(uuid5(UUID(repo["tenant_id"]), "same/" + agent))
    assert run["agent"] == agent and run["base_sha"] == BASE
    assert run["workflow_id"] in platform.starter.runs
    assert (await platform.hook(name, EVENT | fields, delivery="same")).json() == {
        "status": "duplicate"
    }
    assert len((await platform.client.get("/api/v1/runs")).json()) == 1


async def test_rejects_actor_fork_and_private_free_tier(platform):
    await platform.register()
    fields = dict(action="created", issue=ISSUE, comment=COMMENT)
    platform.github.permission = "read"
    assert (await platform.hook("issue_comment", EVENT | fields)).status_code == 403
    platform.github.permission = "write"
    for modified in [
        dict(repository=dict(REPO, private=True)),
        dict(sender=dict(ACTOR, type="Bot")),
    ]:
        assert (await platform.hook("issue_comment", EVENT | fields | modified)).status_code == 403
    pull = dict(PULL, head=dict(PULL["head"], repo=dict(REPO, id=55)))
    assert (
        await platform.hook(
            "pull_request", dict(EVENT, number=3, pull_request=pull, action="opened")
        )
    ).status_code == 403
    assert platform.starter.runs == {}



async def test_pause_preserves_slot_but_prevents_new_manual_and_hook_work(platform):
    repo = await platform.register()
    pause = await platform.client.post(f"/api/v1/repos/{repo['id']}/pause", json={"reason": "Owner paused"})
    assert pause.status_code == 200 and pause.json()["enabled"] and pause.json()["paused"]
    assert (await platform.client.get("/api/v1/entitlements")).json()["usage"]["repos_count"] == 1
    fields = dict(action="opened", issue=ISSUE)
    def no_access(*_):
        pytest.fail("Known blocked repository must not construct remote access")

    state = platform.app.state
    original_access = state.access
    try:
        state.access = no_access
        ignored = await platform.hook("issues", EVENT | fields, delivery="paused-owner")
        assert ignored.json() == {"status": "ignored"}
        manual = await platform.client.post("/api/v1/runs", json={"repo_id": repo["id"], "agent": "fix"})
        assert manual.status_code == 403 and "paused" in manual.json()["detail"]
    finally:
        state.access = original_access
    assert not platform.starter.runs
    assert (await platform.client.post(f"/api/v1/repos/{repo['id']}/resume")).status_code == 200
    started = await platform.hook("issues", EVENT | fields, delivery="resumed-owner")
    assert started.json()["status"] == "queued"


async def test_over_cap_legacy_workspace_does_not_schedule_new_hook_work(platform):
    repo = await platform.register()
    tenant_id = UUID(repo["tenant_id"])
    async with platform.app.state.db.tenant_session(tenant_id) as s:
        for ordinal in (23, 24):
            s.add(Repository(
                tenant_id=tenant_id, installation_id=UUID(repo["installation_id"]),
                github_id=ordinal, full_name=f"legacy/repo-{ordinal}", default_branch="main",
                is_private=False, enabled=True,
            ))
    fields = dict(action="opened", issue=ISSUE)
    def no_access(*_):
        pytest.fail("Known over-limit workspace must not construct remote access")

    state = platform.app.state
    original_access = state.access
    try:
        state.access = no_access
        response = await platform.hook("issues", EVENT | fields, delivery="legacy-over-cap")
        manual = await platform.client.post("/api/v1/runs", json={"repo_id": repo["id"], "agent": "fix"})
    finally:
        state.access = original_access
    assert manual.status_code == 409
    assert manual.json()["detail"]["code"] == "repo_limit_reached"
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "repo_limit_reached" and detail["active_repos"] == 3
    assert not platform.starter.runs
    assert (await platform.client.get("/api/v1/runs")).json() == []
    repos = (await platform.client.get("/api/v1/repos")).json()
    assert sum(row["enabled"] for row in repos) == 3  # A rejected hook never trims the set.
    remove = next(row for row in repos if row["github_id"] == 24)
    assert (await platform.client.patch(
        f"/api/v1/repos/{remove['id']}/activation", json={"enabled": False}
    )).status_code == 200
    new = await platform.hook("issues", EVENT | fields, delivery="restored-cap")
    assert new.status_code == 200, new.text
    assert new.json()["status"] == "queued"
    assert len(platform.starter.runs) == 1


@pytest.mark.parametrize("lifecycle", ["suspend", "remove"])
async def test_committed_installation_change_holds_pending_dispatch_not_existing_replay(
    platform, monkeypatch, lifecycle
):
    from repohive_api.app import dispatch_pending

    await platform.register()
    fields = dict(action="opened", issue=ISSUE)
    started = await platform.hook("issues", EVENT | fields, delivery="original-grant")
    assert started.status_code == 200 and len(platform.starter.runs) == 1
    original = dict(platform.starter.runs)

    async def pending(_, __):
        raise ConnectionError("offline fixture dispatch unavailable")

    with monkeypatch.context() as guarded:
        guarded.setattr(platform.starter, "start", pending)
        held = await platform.hook("issues", EVENT | fields, delivery="pending-old-grant")
        assert held.status_code == 503
    if lifecycle == "suspend":
        update = await platform.hook(
            "installation", dict(sender=ACTOR, installation=INSTALL, action="suspend")
        )
    else:
        update = await platform.hook(
            "installation_repositories",
            dict(sender=ACTOR, installation=INSTALL, action="removed",
                 repositories_removed=[REPO], repositories_added=[]),
        )
    assert update.status_code == 200 and update.json()["status"] == "synced"
    await dispatch_pending(platform.app)
    replay = await platform.hook("issues", EVENT | fields, delivery="original-grant")
    assert replay.status_code == 200 and replay.json() == {"status": "duplicate"}
    assert platform.starter.runs == original


async def test_concurrent_duplicate_and_retry_interrupted_dispatch(platform, monkeypatch):
    await platform.register()
    fields = dict(EVENT, action="opened", issue=ISSUE)
    results = await asyncio.gather(
        *(platform.hook("issues", fields, "concurrent") for _ in range(2))
    )
    assert sorted(r.json()["status"] for r in results) == ["duplicate", "queued"]
    start = platform.starter.start

    async def lost_response(workflow_id, ref):
        await start(workflow_id, ref)
        raise TimeoutError

    monkeypatch.setattr(platform.starter, "start", lost_response)
    assert (await platform.hook("issues", fields, "retry")).status_code == 503
    monkeypatch.setattr(platform.starter, "start", start)
    assert (await platform.hook("issues", fields, "retry")).json() == {"status": "duplicate"}
    assert len(platform.starter.runs) == 2


async def test_rejected_signed_delivery_cannot_be_replayed_after_promotion(platform):
    await platform.register()
    event = dict(EVENT, action="created", issue=ISSUE, comment=COMMENT)
    platform.github.permission = "read"
    assert (await platform.hook("issue_comment", event, "denied")).status_code == 403
    platform.github.permission = "write"
    assert (await platform.hook("issue_comment", event, "denied")).json() == {"status": "duplicate"}
    assert not platform.starter.runs
