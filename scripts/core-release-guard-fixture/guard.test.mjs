import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";

const full = "repohive/core";
const source = "a".repeat(40);
const tree = "b".repeat(40);
const main = "c".repeat(40);
const moved = "d".repeat(40);
const otherTree = "e".repeat(40);
const marker = "f".repeat(64);
const runId = 1908;
const workflowId = 45;
const expectedAttempt = 2;

const approvedFixture = Object.freeze({
  manifest_sha256: marker,
  repository: full,
  schema: "repohive.core-release-arm.v1",
  source_commit: source,
  source_tree: tree,
  target: "production-core",
});

const passedCI = Object.freeze({
  id: runId,
  run_attempt: expectedAttempt,
  workflow_id: workflowId,
  event: "push",
  head_branch: "main",
  head_sha: main,
  status: "completed",
  conclusion: "success",
  head_repository: { full_name: full },
});

const pinnedWorkflow = await readFile(new URL("./deploy.frozen.yml", import.meta.url));
const activeWorkflow = await readFile(new URL("../../.github/workflows/deploy.yml", import.meta.url));
const wrapperWorkflow = await readFile(new URL("../../.github/workflows/core-release-guard-fixture.yml", import.meta.url));
const sha256 = bytes => createHash("sha256").update(bytes).digest("hex");
const blob = bytes => createHash("sha1").update("blob " + bytes.length + "\0").update(bytes).digest("hex");
const pinnedSha = "6ab6b15908aa98772475875517bfbca7014dc19b028a195592ded06d875ff99d";
const activeBlob = "1ffd19d298be982fb2e84298d61aa72b4038f162";

function scriptFromPinnedWorkflow() {
  assert.equal(sha256(pinnedWorkflow), pinnedSha);
  const lines = pinnedWorkflow.toString("utf8").split("\n");
  const index = lines.findIndex(line => line === "          script: |");
  assert.ok(index > 0);
  const remaining = lines.slice(index + 1, -1);
  assert.ok(remaining.length > 0 && remaining.every(line => line === "" || line.startsWith("            ")));
  return remaining.map(line => line.slice(12)).join("\n");
}

const script = new vm.Script("(async () => {\n" + scriptFromPinnedWorkflow() + "\n})()", {
  filename: "pinned-core-release-guard-script",
});

function allowListed(routes, namespace) {
  return new Proxy(Object.freeze(routes), {
    get(table, property) {
      assert.equal(typeof property, "string", namespace + " feature must be explicit");
      assert.ok(Object.hasOwn(table, property), "unexpected " + namespace + " call: " + property);
      return table[property];
    },
  });
}

async function evaluate(options = {}) {
  const calls = [], notices = [], headings = [], rawLines = [], tables = [];
  let refReads = 0;
  const event = { ...passedCI, ...options.eventPatch };
  const readBack = { ...passedCI, ...options.runPatch };
  const arm = Object.hasOwn(options, "arm") ? options.arm : JSON.stringify(approvedFixture);
  const refs = options.refs ?? [main, main];
  const summary = {};
  const summaryRoutes = {
    addHeading: heading => { headings.push(heading); return summary; },
    addRaw: raw => { rawLines.push(raw); return summary; },
    addTable: table => { tables.push(JSON.parse(JSON.stringify(table))); return summary; },
    write: async () => {},
  };
  Object.assign(summary, summaryRoutes);
  const core = allowListed({
    notice: value => { notices.push(value); },
    summary: allowListed(summaryRoutes, "summary"),
  }, "core");
  const request = (name, reply) => async args => {
    assert.equal(args.owner, "repohive");
    assert.equal(args.repo, "core");
    assert.ok(Object.keys(args).every(key => ["owner", "repo", "workflow_id", "run_id", "ref", "commit_sha"].includes(key)));
    calls.push(name);
    if (options.failAt === name) throw new Error("Synthetic read unavailable");
    return { data: reply(args) };
  };
  const github = allowListed({ rest: allowListed({
    actions: allowListed({
      getWorkflow: request("actions.getWorkflow", ({ workflow_id }) => {
        assert.equal(workflow_id, "ci.yml");
        return { id: workflowId, path: ".github/workflows/ci.yml", ...options.workflowPatch };
      }),
      getWorkflowRun: request("actions.getWorkflowRun", ({ run_id }) => {
        assert.equal(run_id, runId);
        return readBack;
      }),
    }, "actions"),
    git: allowListed({
      getRef: request("git.getRef", ({ ref }) => {
        assert.equal(ref, "heads/main");
        assert.ok(refReads < refs.length, "unexpected extra ref read");
        return { object: { type: "commit", sha: refs[refReads++] } };
      }),
      getCommit: request("git.getCommit", ({ commit_sha }) => {
        assert.ok(commit_sha === main || commit_sha === source, "unexpected ref or URL lookup");
        const patch = commit_sha === main ? options.mainPatch : options.sourcePatch;
        return { sha: commit_sha, tree: { sha: tree }, ...patch };
      }),
    }, "git"),
  }, "GitHub REST") }, "GitHub");

  const environmentOnly = Object.freeze({ RELEASE_ARM: arm });
  const process = allowListed({ env: allowListed(environmentOnly, "mutable fixture environment") }, "synthetic process");
  const context = Object.freeze({
    eventName: options.eventName ?? "workflow_run",
    payload: Object.freeze({
      repository: { full_name: options.repository ?? full },
      workflow_run: Object.hasOwn(options, "eventValue") ? options.eventValue : event,
    }),
  });
  const sandbox = Object.assign(Object.create(null), { core, github, process, context, Buffer });
  // The separately SHA-pinned source is the only evaluated code. Its fixture
  // has no real GitHub/token, filesystem, network, artifact, subprocess or OCI.
  assert.equal(await vm.runInNewContext(
    "typeof fetch + ':' + typeof require + ':' + typeof module + ':' + typeof WebSocket",
    sandbox,
  ), "undefined:undefined:undefined:undefined");
  let error = null;
  try {
    await script.runInNewContext(sandbox, {
      timeout: 1000,
      contextCodeGeneration: { strings: false, wasm: false },
    });
  } catch (exc) {
    error = exc;
  }
  return { calls, notices, headings, rawLines, tables, error };
}

function held(result, reason, calls) {
  assert.ifError(result.error);
  assert.deepEqual(result.notices, ["CORE RELEASE HELD (no OCI): " + reason]);
  assert.deepEqual(result.headings, ["Core release held; no deploy"]);
  assert.deepEqual(result.rawLines, [reason]);
  assert.deepEqual(result.tables, []);
  if (calls) assert.deepEqual(result.calls, calls);
}

const trustCalls = ["actions.getWorkflow", "actions.getWorkflowRun"];
const mainCalls = [...trustCalls, "git.getRef", "git.getCommit"];
const allReads = [...mainCalls, "git.getCommit", "git.getRef"];

test("frozen candidate SHA and active deploy source stay distinct; only PR CI can run fixture", () => {
  assert.equal(sha256(pinnedWorkflow), pinnedSha);
  assert.equal(blob(activeWorkflow), activeBlob);
  const control = wrapperWorkflow.toString("utf8");
  assert.match(control, /\n  pull_request:\n    branches: \[s0\]/);
  assert.doesNotMatch(control, /\bworkflow_run\b|\bworkflow_dispatch\b|\bsecrets\.|\boci-cli\b|\brelease_arm\b/i);
  assert.match(control, /\npermissions:\n  contents: read\n/);
  assert.match(control, /persist-credentials: false/);
  assert.match(control, /env -i PATH=/);
});

test("exact valid tree is preflight-eligible only; it cannot authorize, output a key, or deploy", async () => {
  const result = await evaluate();
  assert.ifError(result.error);
  assert.deepEqual(result.calls, allReads);
  assert.deepEqual(result.notices, ["CORE RELEASE PREFLIGHT ELIGIBLE (no OCI, no deployment)."]);
  assert.deepEqual(result.headings, ["Core preflight eligible; no deploy"]);
  assert.deepEqual(result.rawLines, []);
  assert.deepEqual(result.tables[0].slice(1), [
    ["Main CI commit", main],
    ["Approved source commit", source],
    ["Identical source tree", tree],
    ["Canonical CI run / attempt", String(runId) + " / " + String(expectedAttempt)],
  ]);
  assert.doesNotMatch(JSON.stringify(result.tables), new RegExp(marker));
});

for (const [label, options] of [
  ["direct/dispatch event", { eventName: "workflow_dispatch" }],
  ["PR or fork", { eventPatch: { event: "pull_request", head_repository: { full_name: "other/core" } } }],
  ["fork with misleading push", { eventPatch: { head_repository: { full_name: "other/core" } } }],
  ["wrong repository", { repository: "other/core" }],
  ["non-main push", { eventPatch: { head_branch: "s0" } }],
  ["unfinished CI", { eventPatch: { status: "in_progress" } }],
  ["failed CI", { eventPatch: { conclusion: "failure" } }],
  ["missing event", { eventValue: null }],
  ["invalid SHA", { eventPatch: { head_sha: "main" } }],
  ["invalid run ID", { eventPatch: { id: 0 } }],
  ["invalid retry attempt", { eventPatch: { run_attempt: -1 } }],
]) {
  test("rejects " + label + " before any REST reads", async () => {
    held(await evaluate(options), "Not a successful same-repository main push CI.", []);
  });
}

for (const [label, options] of [
  ["wrong workflow file", { workflowPatch: { path: ".github/workflows/other.yml" } }],
  ["wrong reported workflow ID", { runPatch: { workflow_id: 9 } }],
  ["wrong event workflow ID", { eventPatch: { workflow_id: 9 } }],
  ["wrong run ID", { runPatch: { id: 3 } }],
  ["stale retry", { runPatch: { run_attempt: 3 } }],
  ["wrong run commit", { runPatch: { head_sha: moved } }],
  ["replaced run not completed", { runPatch: { status: "queued" } }],
  ["replaced run is not a trusted push", { runPatch: { event: "pull_request_target" } }],
]) {
  test("rejects " + label + " after exact run lookup", async () => {
    held(await evaluate(options), "The canonical hosted CI run or retry attempt did not match the event.", trustCalls);
  });
}

test("rejects already superseded main without reading a release arm", async () => {
  held(await evaluate({ refs: [moved] }), "This CI revision is no longer the exact main tip.",
    [...trustCalls, "git.getRef"]);
});
test("rejects missing/mismatched CI commit tree", async () => {
  for (const mainPatch of [{ sha: moved }, { tree: null }]) {
    held(await evaluate({ mainPatch }), "GitHub did not return an exact tree for the CI revision.", mainCalls);
  }
});
test("ordinary operational hold without pre-armed configuration", async () => {
  held(await evaluate({ arm: undefined }), "No Core release was pre-armed.", mainCalls);
});

for (const [label, arm] of [
  ["oversize", "x".repeat(1025)],
  ["bad JSON", "broken{"],
  ["null", "null"],
  ["array", "[]"],
  ["undeclared property", JSON.stringify({ ...approvedFixture, extra: true })],
  ["wrong repository", JSON.stringify({ ...approvedFixture, repository: "other/core" })],
  ["wrong target", JSON.stringify({ ...approvedFixture, target: "staging" })],
  ["wrong schema", JSON.stringify({ ...approvedFixture, schema: "v99" })],
  ["ref instead of source SHA", JSON.stringify({ ...approvedFixture, source_commit: "main" })],
  ["malformed digest", JSON.stringify({ ...approvedFixture, manifest_sha256: "bad" })],
]) {
  test("rejects " + label + " mutable arm without leaking its content", async () => {
    held(await evaluate({ arm }), "Malformed release-arm record.", mainCalls);
  });
}

test("rejects an approval for another tree, mismatched source, and last-read main movement", async () => {
  held(await evaluate({ arm: JSON.stringify({ ...approvedFixture, source_tree: otherTree }) }),
    "The current CI tree does not match the pre-armed release tree.", mainCalls);
  for (const sourcePatch of [{ sha: moved }, { tree: { sha: otherTree } }]) {
    held(await evaluate({ sourcePatch }), "The pre-armed source commit and tree do not match.",
      [...mainCalls, "git.getCommit"]);
  }
  held(await evaluate({ refs: [main, moved] }), "Main advanced while the release preflight was running.", allReads);
});

test("a REST failure fails closed with no success or deployment output", async () => {
  const result = await evaluate({ failAt: "git.getCommit" });
  assert.match(result.error?.message ?? "", /^Synthetic read unavailable$/);
  assert.deepEqual(result.notices, []);
  assert.deepEqual(result.headings, []);
  assert.deepEqual(result.tables, []);
  assert.deepEqual(result.calls, mainCalls);
});
