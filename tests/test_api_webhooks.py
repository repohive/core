import asyncio
from uuid import UUID, uuid5

import pytest
from conftest import ACTOR, BASE, HEAD, INSTALL, ISSUE, PULL, REPO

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
