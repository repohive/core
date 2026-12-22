#!/usr/bin/env bash
# GitHub-hosted read-only verify. No deploy or authenticated registry access.
set -euo pipefail
umask 077
pins="$(cd "$(dirname "$0")" && pwd -P)/pins.json"
scratch="$(mktemp -d "${RUNNER_TEMP:-/tmp}/repohive-s0-builds.XXXXXXXX")"
containers=()
cleanup() {
  for name in "${containers[@]}"; do docker rm -f "$name" >/dev/null 2>&1 || true; done
  rm -rf -- "$scratch"
}
trap cleanup EXIT
mkdir -- "$scratch"/{git-home,docker-config,contexts,source,control}
export DOCKER_CONFIG="$scratch/docker-config"
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
docker version --format 'Docker server {{.Server.Version}} / {{.Server.Arch}}'
docker compose version

jq -e 'type == "object" and (keys == ["core", "docs", "platform", "site"]) and
  all(.[]; type == "object" and (keys == ["commit","tree"]) and
    all(.[]; type == "string" and test("^[0-9a-f]{40}$")))' "$pins" >/dev/null

# Keep all build contexts pure tracked data; Git repositories and git index
# live in a different directory and are never in Docker's build context.
for service in core platform docs site; do
  commit="$(jq -er --arg s "$service" '.[$s].commit' "$pins")"
  want_tree="$(jq -er --arg s "$service" '.[$s].tree' "$pins")"
  src="$scratch/source/$service"
  ctx="$scratch/contexts/$service"
  mkdir -- "$src" "$ctx"
  HOME="$scratch/git-home" git -C "$src" -c init.templateDir="$scratch/git-home" init --quiet
  HOME="$scratch/git-home" git -C "$src" -c credential.helper= -c protocol.file.allow=never \
    fetch --no-tags --depth=1 --quiet "https://github.com/repohive/$service.git" "$commit"
  test "$(git -C "$src" rev-parse FETCH_HEAD)" = "$commit"
  test "$(git -C "$src" rev-parse FETCH_HEAD^{tree})" = "$want_tree"
  git -C "$src" archive --format=tar "$commit" | tar -xf - -C "$ctx"
  if find "$ctx" \( -name .git -o -name node_modules -o -name .next -o -name .npmrc -o -name .env  \
    -o \( -name '.env.*' ! -name .env.example \) \) \
    -print -quit | grep -q .; then
    echo "Unexpected local build/config input in $service context" >&2
    exit 1
  fi
  printf '%s commit=%s tree=%s\n' "$service" "$commit" "$want_tree"
done

suffix="${scratch##*.}"
tag="rh-s0-${suffix,,}"
ctx="$scratch/contexts"

# Separate strict dependency-stage controls for Platform and unchanged Site.
# This does not change the stock image builds or assert their fallback was
# removed. If source commands drift, reject instead of silently dropping this
# independent check. Both checks also still run if a later pin is already strict.
for service in platform site; do
  strict="$scratch/control/$service.Dockerfile"
  awk '
    $0 == "COPY package.json pnpm-lock.yaml* ./" || $0 == "COPY package.json pnpm-lock.yaml ./" {
      print "COPY package.json pnpm-lock.yaml ./"; copy++; next
    }
    $0 == "RUN pnpm install --frozen-lockfile || pnpm install" || $0 == "RUN pnpm install --frozen-lockfile" {
      print "RUN pnpm install --frozen-lockfile"; install++; next
    }
    { print }
    END { if (copy != 1 || install != 1) exit 1 }
  ' "$ctx/$service/Dockerfile" > "$strict"
  test -s "$ctx/$service/pnpm-lock.yaml"
  docker build --pull --progress=plain --target deps -t "$tag:$service-locked" \
    --file "$strict" "$ctx/$service"
done

build() {
  local image="$1" context="$2" file="$3"
  docker build --pull --no-cache --progress=plain -t "$tag:$image" --file "$file" "$context"
  docker image inspect "$tag:$image" --format '{{.Id}} {{.Os}}/{{.Architecture}}'
}
for service in api worker sandbox; do
  build "$service" "$ctx/core" "$ctx/core/infra/docker/Dockerfile.$service"
done
for service in platform docs site; do
  build "$service" "$ctx/$service" "$ctx/$service/Dockerfile"
done

# Networkless image checks only; importing modules is not Core runtime
# qualification with PostgreSQL, Temporal or external sandbox credentials.
docker run --rm --network=none --cap-drop=ALL --security-opt=no-new-privileges \
  --entrypoint python "$tag:api" -c 'import os; import repohive_api.main; assert os.geteuid() != 0'
docker run --rm --network=none --cap-drop=ALL --security-opt=no-new-privileges \
  --entrypoint python "$tag:worker" -c 'import os; import repohive_worker.main; assert os.geteuid() != 0'
docker run --rm --network=none --cap-drop=ALL --security-opt=no-new-privileges \
  --entrypoint sh "$tag:sandbox" -ec \
  'test "$(id -u)" != 0; test -w /workspace; node --version; test "$(pnpm --version)" = 10.32.1; uv --version'

# Next images answer within their own isolated loopback. No port publishes,
# mount, worker, OAuth, contact POST, real site call, or reference activation.
frontend_smoke() {
  local service="$1" path="$2" expected="$3" name="$tag-$1"
  containers+=("$name")
  docker run -d --rm --network=none --cap-drop=ALL --security-opt=no-new-privileges \
    --name "$name" "$tag:$service" >/dev/null
  docker exec "$name" node --input-type=module -e '
    import assert from "node:assert/strict";
    const [path, expected, service] = process.argv.slice(1);
    const deadline = Date.now() + 15_000;
    let response;
    while (!response && Date.now() < deadline) {
      response = await fetch("http://127.0.0.1:3000" + path, {
        signal: AbortSignal.timeout(1000), redirect: "manual",
      }).catch(() => null);
      if (!response) await new Promise(resolve => setTimeout(resolve, 200));
    }
    assert.ok(response, service + " not available");
    assert.equal(response.status, 200);
    assert.match(response.headers.get("content-type") ?? "", /^text\/html\b/);
    assert.ok((await response.text()).includes(expected), service + " expected entry not served");
    if (service === "platform") {
      const gated = await fetch("http://127.0.0.1:3000/reference/uic/book/index.html", {
        signal: AbortSignal.timeout(3000), redirect: "manual",
      });
      assert.equal(gated.status, 404);
      assert.match(gated.headers.get("cache-control") ?? "", /\bno-store\b/);
      assert.equal(await gated.text(), "");
    }' "$path" "$expected" "$service"
  docker rm -f "$name" >/dev/null
}
frontend_smoke platform /login 'Sign in to RepoHive'
frontend_smoke docs / RepoHive
frontend_smoke site '/?redirect=false' RepoHive

# Create only dummy interpolation inputs, after Docker contexts have been used.
# Parse production config but do not print its environment or start any stack.
cat > "$ctx/core/.env" <<'FIXTURE'
POSTGRES_PASSWORD=s0-fixture-password
GITHUB_APP_ID=12345
GITHUB_APP_SLUG=repohive-s0-fixture
GITHUB_APP_PRIVATE_KEY=s0-fixture-private-key-not-usable
GITHUB_APP_PRIVATE_KEY_PATH=/run/fixture/nonexistent.pem
GITHUB_APP_CLIENT_ID=s0-fixture-client-id
GITHUB_APP_CLIENT_SECRET=s0-fixture-client-secret
GITHUB_WEBHOOK_SECRET=s0-fixture-webhook-secret
AUTH_COOKIE_DOMAIN=.fixture.invalid
FIXTURE
compose_cfg() {
  local file="$1"
  shift
  env -i PATH="$PATH" HOME="$scratch/git-home" DOCKER_CONFIG="$DOCKER_CONFIG" docker compose \
    --project-directory "$ctx/core" --env-file "$ctx/core/.env" -f "$ctx/core/$file" config "$@"
}
compose_cfg docker-compose.yml --quiet
compose_cfg docker-compose.prod.yml --quiet
compose_cfg docker-compose.prod.yml --format json | jq -e --arg ctx "$ctx" '
  .services as $svc |
  ($svc | keys) == ["api", "docs", "platform", "postgres", "site", "temporal", "worker"] and
  $svc.api.build.context == ($ctx + "/core") and
  $svc.api.build.dockerfile == "infra/docker/Dockerfile.api" and
  $svc.worker.build.context == ($ctx + "/core") and
  $svc.worker.build.dockerfile == "infra/docker/Dockerfile.worker" and
  ([ "platform", "docs", "site" ] | all(.[]; . as $name |
    $svc[$name].build.context == ($ctx + "/" + $name) and $svc[$name].build.dockerfile == "Dockerfile")) and
  ([["api", "8000"], ["site", "3100"], ["platform", "3101"], ["docs", "3102"]] | all(.[]; . as [$name, $port] |
    ($svc[$name].ports | length) == 1 and $svc[$name].ports[0].host_ip == "127.0.0.1" and
    ($svc[$name].ports[0].published | tostring) == $port)) and
  ($svc.postgres.environment.POSTGRES_PASSWORD == "s0-fixture-password") and
  $svc.platform.environment.API_INTERNAL_URL == "http://api:8000" and
  (["api", "worker"] | all(.[]; . as $n | $svc[$n].environment |
    .GITHUB_APP_ID == "12345" and .GITHUB_APP_SLUG == "repohive-s0-fixture" and
    .GITHUB_APP_PRIVATE_KEY == "s0-fixture-private-key-not-usable" and
    .GITHUB_APP_PRIVATE_KEY_PATH == "/run/fixture/nonexistent.pem" and
    .GITHUB_APP_CLIENT_ID == "s0-fixture-client-id" and
    .GITHUB_APP_CLIENT_SECRET == "s0-fixture-client-secret" and
    .GITHUB_WEBHOOK_SECRET == "s0-fixture-webhook-secret" and .AUTH_COOKIE_DOMAIN == ".fixture.invalid"))
' >/dev/null
echo "S0 CLEAN BUILD + NETWORKLESS IMAGE SMOKES + DUMMY COMPOSE MODEL VERIFIED"
