"""Completion gate rejects placeholder/stub work and checks every acceptance criterion."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from repohive_agents.completeness import (
    DiffReview,
    check_criteria_deterministically,
    check_criteria_evidence,
    find_placeholder_markers,
)
from repohive_agents.contract import build_task_contract
from repohive_agents.gate import evaluate_completion_gate
from repohive_agents.orchestrator import _honest_summary
from repohive_agents.tools import FinishArgs
from repohive_contracts import RepoEnvironment, RepoPolicy
from repohive_policy import BaseConfiguration, sanitize_output
from repohive_sandbox import LocalTestSandboxDriver, ZeroCredentialGuard

FIXTURES = Path(__file__).parent / "fixtures" / "pr3"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        text=True,
    ).strip()


def _policy(verify: list[str]) -> RepoPolicy:
    return RepoPolicy.model_validate(
        {"agents": {"fix": {"enabled": True, "allow": ["**"]}}, "verify": {"commands": verify}}
    )


async def _runner_for(repo: Path):
    if not shutil.which("bwrap"):
        pytest.skip("Linux local sandbox requires bubblewrap")
    runner = LocalTestSandboxDriver(ZeroCredentialGuard(public_env={"CI": "true"}))
    sha = _git(repo, "rev-parse", "HEAD")
    await runner.start(RepoEnvironment())
    await runner.clone_repo(str(repo), sha, None)
    return runner, sha


def _approve_all(contract_ids_from: list[str] | None = None):
    async def reviewer(contract, patch, changes, verify_text):
        return DiffReview(
            verdicts=[
                {"id": c.id, "met": True, "reason": "ok"} for c in contract.acceptance_criteria
            ]
        )

    return reviewer


def _pr3_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "ttb"
    shutil.copytree(FIXTURES / "base", repo)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo


async def _gate(runner, sha, request, finish, policy, reviewer):
    config = BaseConfiguration(sha, policy, RepoEnvironment(), {})
    contract = build_task_contract("fix", request, config)
    return contract, await evaluate_completion_gate(
        attempt=1,
        agent="fix",
        contract=contract,
        finish_args=finish,
        runner=runner,
        config=config,
        scope=(),
        task_key=None,
        edits_made=1,
        commands_after_last_edit=[],
        reviewer=reviewer,
    )


def _evidence(contract) -> dict[str, str]:
    return {
        c.id: "npm test exited 0 and dist/bookmarklet.txt measured 441 chars"
        for c in contract.acceptance_criteria
    }


async def test_pr3_placeholder_diff_is_rejected(tmp_path):
    repo = _pr3_repo(tmp_path)
    runner, sha = await _runner_for(repo)
    try:
        subprocess.run(  # noqa: ASYNC221
            ["git", "-C", runner_dir(runner), "apply", str(FIXTURES / "pr3.diff")],
            check=True,  # noqa: ASYNC221
        )
        request = (FIXTURES / "issue2.md").read_text()
        config = BaseConfiguration(sha, _policy(["npm test"]), RepoEnvironment(), {})
        contract = build_task_contract("fix", request, config)
        finish = FinishArgs(
            summary="Implemented loader. All tests pass.",
            confidence=0.9,
            criteria_evidence=_evidence(contract),
        )
        _, outcome = await _gate(
            runner, sha, request, finish, _policy(["npm test"]), _approve_all()
        )
    finally:
        await runner.stop()
    assert not outcome.accepted
    joined = "\n".join(outcome.reasons)
    assert "placeholder" in joined.lower()
    assert "not yet published" in joined.lower() or "unfinished" in joined.lower()


def runner_dir(runner) -> str:
    return str(runner.directory.name)


async def test_real_bundle_built_by_build_script_passes(tmp_path):
    repo = _pr3_repo(tmp_path)
    runner, sha = await _runner_for(repo)
    try:
        d = Path(runner_dir(runner))
        subprocess.run(["git", "-C", str(d), "apply", str(FIXTURES / "pr3.diff")], check=True)  # noqa: ASYNC221
        # Replace the placeholder with a real bundle built from the sources.
        alert = "if(window.TILE_TANGLE_BOT_BUNDLE_PLACEHOLDER)alert('ERROR: Bundle not yet published.');"
        bm = (d / "dist" / "bookmarklet.txt").read_text().replace(alert, "")
        (d / "dist" / "bookmarklet.txt").write_text(bm)
        build = (d / "scripts" / "build.mjs").read_text().replace(alert, "")
        build = build.replace(
            "console.log('userscript bytes'",
            "writeFileSync(join(root, 'dist/tile-tangle-bot.bundle.js'), body);\n"
            "console.log('userscript bytes'",
        )
        (d / "scripts" / "build.mjs").write_text(build)
        subprocess.run(["npm", "run", "build"], cwd=d, check=True, capture_output=True)  # noqa: ASYNC221
        bundle = (d / "dist" / "tile-tangle-bot.bundle.js").read_text()
        assert "findWords" in bundle and len(bundle) > 10_000
        request = (FIXTURES / "issue2.md").read_text()
        config = BaseConfiguration(sha, _policy(["npm test"]), RepoEnvironment(), {})
        contract = build_task_contract("fix", request, config)
        finish = FinishArgs(
            summary="Real loader and bundle.", confidence=0.9, criteria_evidence=_evidence(contract)
        )
        _, outcome = await _gate(
            runner, sha, request, finish, _policy(["npm test"]), _approve_all()
        )
    finally:
        await runner.stop()
    assert outcome.accepted, "\n".join(outcome.reasons)
    assert outcome.verify_status == "passed"


async def test_independent_review_unmet_criterion_rejects(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "app.py").write_text("VALUE = 0\n")
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    runner, sha = await _runner_for(repo)

    async def reviewer(contract, patch, changes, verify_text):
        ids = [c.id for c in contract.acceptance_criteria if c.required]
        return DiffReview(
            verdicts=[
                {"id": i, "met": i != ids[-1], "reason": "behaviour unchanged not shown"}
                for i in ids
            ]
        )

    try:
        (Path(runner_dir(runner)) / "app.py").write_text("VALUE = 42\n")
        request = "Fix compute():\n- compute must return 42\n- keep the public API unchanged"
        config = BaseConfiguration(sha, _policy([]), RepoEnvironment(), {})
        contract = build_task_contract("fix", request, config)
        finish = FinishArgs(summary="Fixed", confidence=0.9, criteria_evidence=_evidence(contract))
        _, outcome = await _gate(runner, sha, request, finish, _policy([]), reviewer)
        _, missing = await _gate(runner, sha, request, finish, _policy([]), None)
    finally:
        await runner.stop()
    assert not outcome.accepted
    assert any("Independent review: criterion" in r for r in outcome.reasons)
    assert not missing.accepted
    assert any("review is not configured" in r for r in missing.reasons)


def test_placeholder_markers_only_flag_new_additions():
    patch = (
        "diff --git a/src/a.js b/src/a.js\n--- a/src/a.js\n+++ b/src/a.js\n@@ -1 +1,3 @@\n"
        "+// TODO implement\n+function f() { throw new Error('not implemented'); }\n"
    )
    assert len(find_placeholder_markers(patch, {"src/a.js": ""})) == 2
    assert (
        find_placeholder_markers(patch, {"src/a.js": "// TODO implement\nnot implemented\n"}) == []
    )
    docs = "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1,2 @@\n+TODO list\n"
    assert find_placeholder_markers(docs, {}) == []


def test_deterministic_criteria_checks_size_and_tests():
    config = BaseConfiguration("a" * 40, _policy([]), RepoEnvironment(), {})
    contract = build_task_contract(
        "fix",
        "Bookmarklet\n- dist/bookmarklet.txt must be under 2,000 chars\n- add a test asserting the length",
        config,
    )
    reasons = check_criteria_deterministically(contract, {"dist/bookmarklet.txt": "x" * 5000})
    assert any("not under 2000" in r for r in reasons)
    assert any("requires a test" in r for r in reasons)
    ok = check_criteria_deterministically(
        contract, {"dist/bookmarklet.txt": "x" * 400, "test/size.test.mjs": "t"}
    )
    assert ok == []
    vague = check_criteria_evidence(contract, {c.id: "done" for c in contract.acceptance_criteria})
    assert vague and "not concrete" in vague[0]


def test_summary_cannot_claim_verification_passed_unless_gate_passed():
    assert (
        _honest_summary("Fixed it. Verification: passed", "passed")
        == "Fixed it. Verification: passed"
    )
    skipped = _honest_summary("Fixed it. Verification: passed", "skipped")
    assert "Verification: passed" not in skipped and "skipped" in skipped
    assert "tests passed" not in _honest_summary("All tests passed", "failed").lower()


def test_sanitize_keeps_links_and_neutralizes_mentions_and_dangerous_schemes():
    text = "See https://github.com/o/r/pull/3 and http://example.com @org <b>x</b> javascript:alert(1) [a](https://x.y)"
    out = sanitize_output(text)
    assert "https://github.com/o/r/pull/3" in out
    assert "http://example.com" in out
    assert "https：" not in out
    assert "@org" not in out and "@\u200borg" in out
    assert "<b>" not in out
    assert "javascript:" not in out
    assert "[a]" not in out


_REPO = "stashdev-arcade/tile-tangle-bot"


def _fetch_map(table):
    calls = []

    async def fetcher(url):
        calls.append(url)
        return table.get(url, 404)

    fetcher.calls = calls
    return fetcher


async def _gate_with(runner, sha, request, finish, policy, fetcher, repo_name=_REPO):
    config = BaseConfiguration(sha, policy, RepoEnvironment(), {})
    contract = build_task_contract("fix", request, config)
    return await evaluate_completion_gate(
        attempt=1,
        agent="fix",
        contract=contract,
        finish_args=finish,
        runner=runner,
        config=config,
        scope=(),
        task_key=None,
        edits_made=1,
        commands_after_last_edit=[],
        reviewer=_approve_all(),
        url_fetcher=fetcher,
        repo_name=repo_name,
    )


async def test_pr4_dead_runtime_url_is_rejected(tmp_path):
    repo = _pr3_repo(tmp_path)
    runner, sha = await _runner_for(repo)
    try:
        d = runner_dir(runner)
        subprocess.run(  # noqa: ASYNC221
            ["git", "-C", d, "apply", str(Path(__file__).parent / "fixtures" / "pr4" / "pr4.diff")],
            check=True,
        )
        request = (FIXTURES / "issue2.md").read_text()
        config = BaseConfiguration(sha, _policy(["npm test"]), RepoEnvironment(), {})
        contract = build_task_contract("fix", request, config)
        finish = FinishArgs(
            summary="Loader and bundle.", confidence=0.9, criteria_evidence=_evidence(contract)
        )
        outcome = await _gate_with(
            runner, sha, request, finish, _policy(["npm test"]), _fetch_map({})
        )
    finally:
        await runner.stop()
    assert not outcome.accepted
    joined = "\n".join(outcome.reasons)
    assert "https://tiletangle.stashdev.com/bookmarklet-bundle.js" in joined
    assert "HTTP 404" in joined


async def test_jsdelivr_url_for_file_added_by_change_passes_without_network(tmp_path):
    repo = _pr3_repo(tmp_path)
    runner, sha = await _runner_for(repo)
    fetcher = _fetch_map({})
    try:
        d = Path(runner_dir(runner))
        subprocess.run(  # noqa: ASYNC221
            [
                "git",
                "-C",
                str(d),
                "apply",
                str(Path(__file__).parent / "fixtures" / "pr4" / "pr4.diff"),
            ],
            check=True,
        )
        dead = "https://tiletangle.stashdev.com/bookmarklet-bundle.js?v=1.0.0"
        live = "https://cdn.jsdelivr.net/gh/stashdev-arcade/tile-tangle-bot@main/dist/tile-tangle-bot.bundle.js"
        for name in ("dist/bookmarklet.txt", "scripts/build.mjs", "README.md"):
            p = d / name
            p.write_text(
                p.read_text().replace(dead, live + "?v=1.0.0").replace(dead.split("?")[0], live)
            )
        request = (FIXTURES / "issue2.md").read_text()
        config = BaseConfiguration(sha, _policy(["npm test"]), RepoEnvironment(), {})
        contract = build_task_contract("fix", request, config)
        finish = FinishArgs(
            summary="Loader and bundle.", confidence=0.9, criteria_evidence=_evidence(contract)
        )
        outcome = await _gate_with(runner, sha, request, finish, _policy(["npm test"]), fetcher)
    finally:
        await runner.stop()
    assert outcome.accepted, "\n".join(outcome.reasons)
    assert not any("jsdelivr" in c for c in fetcher.calls)


async def test_jsdelivr_url_for_missing_repo_file_is_rejected(tmp_path):
    repo = _pr3_repo(tmp_path)
    runner, sha = await _runner_for(repo)
    try:
        d = Path(runner_dir(runner))
        subprocess.run(  # noqa: ASYNC221
            [
                "git",
                "-C",
                str(d),
                "apply",
                str(Path(__file__).parent / "fixtures" / "pr4" / "pr4.diff"),
            ],
            check=True,
        )
        dead = "https://tiletangle.stashdev.com/bookmarklet-bundle.js?v=1.0.0"
        wrong = "https://cdn.jsdelivr.net/gh/stashdev-arcade/tile-tangle-bot@main/dist/missing.bundle.js"
        for name in ("dist/bookmarklet.txt", "scripts/build.mjs", "README.md"):
            p = d / name
            p.write_text(p.read_text().replace(dead, wrong).replace(dead.split("?")[0], wrong))
        request = (FIXTURES / "issue2.md").read_text()
        config = BaseConfiguration(sha, _policy(["npm test"]), RepoEnvironment(), {})
        contract = build_task_contract("fix", request, config)
        finish = FinishArgs(
            summary="Loader and bundle.", confidence=0.9, criteria_evidence=_evidence(contract)
        )
        outcome = await _gate_with(
            runner, sha, request, finish, _policy(["npm test"]), _fetch_map({wrong: 200})
        )
    finally:
        await runner.stop()
    assert not outcome.accepted
    assert any("dist/missing.bundle.js" in r and "does not exist" in r for r in outcome.reasons)


def test_runtime_url_extraction_and_repo_mapping():
    from repohive_agents.completeness import repo_path_for_url, runtime_urls

    changes = {
        "dist/bookmarklet.txt": "javascript:var s=document.createElement('script');s.src='https://a.example/x.js?v=1';",
        "src/a.js": "fetch(\"https://b.example/data.json\"); import('https://c.example/m.js'); const u='https://ignored.example/readme';",
        "README.md": "The bundle is served at https://d.example/bundle.js. \nThe project homepage is https://e.example/docs.js.",
    }
    urls = runtime_urls(changes)
    assert set(urls) == {
        "https://a.example/x.js?v=1",
        "https://b.example/data.json",
        "https://c.example/m.js",
        "https://d.example/bundle.js",
    }
    assert repo_path_for_url("https://cdn.jsdelivr.net/gh/O/R@main/dist/b.js", "o/r") == "dist/b.js"
    assert repo_path_for_url("https://cdn.jsdelivr.net/gh/o/r/dist/b.js", "o/r") == "dist/b.js"
    assert (
        repo_path_for_url("https://raw.githubusercontent.com/o/r/main/dist/b.js", "o/r")
        == "dist/b.js"
    )
    assert repo_path_for_url("https://cdn.jsdelivr.net/gh/other/r@main/dist/b.js", "o/r") is None
