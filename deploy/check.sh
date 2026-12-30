#!/usr/bin/env bash
# Use only on a disposable Linux runner. No host ports or cloud credentials.
set -euo pipefail
scratch=$(mktemp -d)
network=$(docker network create --internal "hub-test-$$")
emulator=
api=
cleanup() {
  if [[ -n "$api" ]]; then docker rm -f "$api" >/dev/null || true; fi
  if [[ -n "$emulator" ]]; then docker rm -f "$emulator" >/dev/null || true; fi
  docker network rm "$network" >/dev/null || true
  python3.12 -ISB -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$scratch"
}
trap cleanup EXIT
python3.12 -ISB deploy/context.py "$scratch/context"
# In PRs, exercise the Docker 20.10 API against the runner's classic
# builder when available. Main uses BuildKit for the same full smoke test.
builder=(env DOCKER_BUILDKIT=1 docker)
if [[ ${GITHUB_EVENT_NAME:-} == pull_request || ${HUB_TEST_LEGACY:-0} == 1 ]]; then
  docker version --format 'Docker server {{.Server.Version}}, minimum API {{.Server.MinAPIVersion}}'
  classic=(env DOCKER_BUILDKIT=0 DOCKER_API_VERSION=1.41 docker)
  # This tiny negative control uses no base image, packages or network.
  if "${classic[@]}" build --network none -f - "$scratch/context" >"$scratch/probe" 2>&1 <<'CONTROL'
FROM scratch
COPY --chmod=444 service/requirements.txt /app/requirements.txt
CONTROL
  then
    echo "Classic builder unexpectedly accepted the BuildKit-only control" >&2
    exit 1
  elif grep -F 'the --chmod option requires BuildKit' "$scratch/probe"; then
    echo "Reproduced classic COPY failure with API 1.41. Testing the portable runtime."
    builder=("${classic[@]}")
  elif [[ ${HUB_TEST_LEGACY:-0} != 1 ]] && grep -Eiq 'client version 1.41 is too old|legacy builder (has been|is) removed' "$scratch/probe"; then
    echo "Classic builder unavailable on this runner. Using BuildKit."
  else
    cat "$scratch/probe" >&2
    exit 1
  fi
fi
"${builder[@]}" build --platform linux/amd64 -t hub-runtime:local "$scratch/context"
verify_image() {
  docker run --read-only --network none --rm "$1" python -ISB -c '
import hashlib, json, os
from pathlib import Path
assert os.getuid() == os.getgid() == 10001
files = list(Path(".").rglob("*"))
assert not any(p.is_symlink() for p in files)
for p in files:
    if p.is_file():
        assert p.stat().st_uid == 0 and p.stat().st_mode & 0o7777 == 0o444, p
print(json.dumps({p.as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()}))
' > "$scratch/observed"
  python3.12 -ISB - "$2" "$scratch/observed" "$3" <<'PY'
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
expected = {}
for file in root.rglob("*"):
    if file.is_file() and file.name != "Dockerfile":
        path = file.relative_to(root).as_posix().split("/src/")[-1]
        if path in ("service/requirements.txt", "service/google-requirements.txt"):
            path = "requirements.txt"
        expected[path] = hashlib.sha256(file.read_bytes()).hexdigest()
assert len(expected) == int(sys.argv[3]) and expected == json.loads(Path(sys.argv[2]).read_bytes())
print("Runtime UID, root-owned mode 0444 and",len(expected),"application files match the approved input hashes")
PY
}

verify_image hub-runtime:local "$scratch/context" 12
python3.12 -ISB deploy/context.py --google-reader "$scratch/google"
"${builder[@]}" build --platform linux/amd64 -t hub-reader:local "$scratch/google"
verify_image hub-reader:local "$scratch/google" 11
mkdir -p "$scratch/reader"/{deploy,service}
cp service/{demo,test_google_reader,test_google_cloud}.py "$scratch/reader/service"
cp deploy/{rain.csv,registry.json} "$scratch/reader/deploy"
# Test layers inherit a non-root user. Normalize public fixture modes even
# when the caller has a restrictive umask.
find "$scratch/reader" -type f -exec chmod 0444 {} +
docker build -t reader-contracts:local -f - "$scratch/reader" <<'DOCKERFILE'
FROM hub-reader:local
COPY deploy/ /app/deploy/
COPY service/ /app/service/
DOCKERFILE
docker run --network none --rm --read-only --tmpfs /tmp reader-contracts:local \
  python -m unittest -v service.test_google_reader
mkdir -p "$scratch/check"/{deploy,service,packages/dataset-pointer-core/tests}
cp deploy/test.Dockerfile "$scratch/check/Dockerfile"
cp service/{setup,demo,test_cloud,test_service,test_oauth}.py "$scratch/check/service"
cp deploy/{rain.csv,registry.json} "$scratch/check/deploy"
cp packages/dataset-pointer-core/tests/test_contract.py "$scratch/check/packages/dataset-pointer-core/tests/"
find "$scratch/check" -type f -exec chmod 0444 {} +
docker build -t hub-contracts:local "$scratch/check"
docker run --network none --rm hub-contracts:local python -m unittest -v service.test_service service.test_oauth

# Only copy ephemeral test keys into the client. The server receives the digest file.
mkdir "$scratch/keys"
python3.12 -ISB - "$scratch/keys" <<'PY'
import hashlib, json, secrets, sys
from pathlib import Path
directory = Path(sys.argv[1])
roles = []
for action in ("read", "publish"):
    key = secrets.token_urlsafe(32)
    p = directory / action
    p.write_text(key)
    p.chmod(0o444)
    roles.append({"read": [], "publish": [], action: ["rain_lab"],
                  "sha256": hashlib.sha256(key.encode()).hexdigest()})
cfg = {"datasets": json.loads(Path("deploy/registry.json").read_bytes()), "access": roles}
path = directory / "config.json"
path.write_text(json.dumps(cfg))
path.chmod(0o444)
PY
emulator=$(docker run -d --network "$network" --network-alias emulator \
  -e CLOUDSDK_CORE_DISABLE_USAGE_REPORTING=true -e CLOUDSDK_CORE_DISABLE_PROMPTS=1 \
  gcr.io/google.com/cloudsdktool/google-cloud-cli:emulators@sha256:a3c59aaecf004bc3f1d17fa32e2603480b443357886350aed6a7089ee9a6f836 \
  gcloud emulators firestore start --host-port=0.0.0.0:8080 --project=demo-hub --quiet)
client=(docker run --rm --network "$network" --read-only --tmpfs /tmp)
"${client[@]}" hub-contracts:local python -c '
import socket, time
for _ in range(60):
    try:
        socket.create_connection(("emulator",8080),timeout=1).close()
        break
    except OSError:
        time.sleep(1)
else:
    raise RuntimeError("Emulator unavailable")
'
"${client[@]}" -e FIRESTORE_EMULATOR_HOST=emulator:8080 hub-contracts:local \
  python -m unittest -v service.test_cloud
"${client[@]}" -e FIRESTORE_EMULATOR_HOST=emulator:8080 reader-contracts:local \
  python -m unittest -v service.test_google_cloud
start() {
  api=$(docker run -d --network "$network" --network-alias hub \
    --read-only --tmpfs /tmp -e PORT=8080 -e HUB_STORE=firestore \
    -e HUB_DATABASE=hub-local -e HUB_PROJECT=demo-hub -e HUB_HOSTS=hub:8080 \
    -e HUB_CONFIG=/config.json -e FIRESTORE_EMULATOR_HOST=emulator:8080 \
    -v "$scratch/keys/config.json:/config.json:ro" hub-runtime:local)
  "${client[@]}" hub-contracts:local python -c '
import time, httpx2
with httpx2.Client(trust_env=False) as h:
    for _ in range(25):
        try:
            if h.get("http://hub:8080/health").json() == {"ok":True}: break
        except httpx2.HTTPError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("Service unavailable")
    assert h.post("http://hub:8080/mcp").status_code == 401
'
}
exercise() {
  "${client[@]}" -v "$scratch/keys:/keys:ro" hub-contracts:local python -c '
import asyncio,sys
from pathlib import Path
import httpx2
from service.demo import inspect
async def verify():
    url = "http://hub:8080"
    def auth(role):
        return {"Authorization": "Bearer " + Path("/keys",role).read_text()}
    async with httpx2.AsyncClient(trust_env=False,timeout=20) as h:
        if sys.argv[1]=="seed":
            headers={**auth("publish"), "If-None-Match":"*", "X-Sequence":"1","Content-Type":"text/csv"}
            resp = await h.put(url+"/v1/datasets/rain_lab/snapshot",headers=headers,content=Path("deploy/rain.csv").read_bytes())
            resp.raise_for_status()
            assert resp.json()["count"] == 3
        h.headers.update(auth("read"))
        page = await inspect(h,url)
        assert page["items"] == [{"sample":"A","mm":7}] and page["next_cursor"]
        print("Verified synthetic publication via MCP", sys.argv[1], page["dataset_version"])
asyncio.run(verify())
' "$1"
}
start
exercise seed
docker rm -f "$api" >/dev/null
api=
start
exercise read
echo "Runtime replacement preserved the Firestore snapshot. MCP recovery passed."
