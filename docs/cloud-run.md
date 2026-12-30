# Cloud Run deployment and recovery

These commands target a **fresh, dedicated project** under your control. They
create chargeable resources. Set a budget alert and a separate time and
resource limit. Alerts alone do not stop spending.
The automated test uses an emulator and cannot establish IAM, billing, regional
availability or live durability. Use disposable synthetic data for the first
deployment. This guide assumes Bash, Docker Buildx, a current Google Cloud CLI
and the Python environment from the [quickstart](../README.md).

## What the live test verified

A one-time test used [public source `f1e59e1f`](https://github.com/wxyz-claw/family-data-hub-core/commit/f1e59e1f00c59eafa65c649e8b9268f1d24aaf27)
in a disposable project. Cloud Build used the classic Docker builder
to turn the 13-file export into an image. The test pinned the resulting image by digest,
required Cloud Run IAM and used a dedicated named Firestore database.

| Check | Observed result |
| --- | --- |
| Publish and query | The HTTP API accepted three synthetic rain observations. On the first revision the official MCP client listed four read tools and returned the expected row and a pagination cursor. The version and provenance matched the HTTP response. |
| Reject a malformed update | HTTP 400. The preceding version remained readable. |
| Enforce access | Anonymous access returned 403. A valid IAM caller without an app key received 401. The read key could not publish and the publish key could not call MCP. Both returned 403. |
| Change revisions | Two revisions used the same image. Cloud Run recorded 100% of traffic on the second revision despite a client timeout. |

**Limits of the test.** The CLI timed out while switching traffic. The test
ended before an MCP query on the second revision or a rollback to the first.
Browser OAuth was outside its scope. The temporary project was shut down.
The Buildx commands below are an alternative to the remote build used in
the test. The tagged rehearsal and recovery steps are instructions for your
own environment.

## 1. Choose an isolation boundary

One owner gets one service, runtime identity and dedicated named Firestore
database. Server SDK access uses IAM and bypasses client security rules.
Never share the database with other workloads. Check inherited organization,
folder and project IAM. Stop if public principals, broad invoker rights or
unintended database access apply. Use a separate administrator for provisioning.
The runtime needs no project-wide editor, registry writer or service account
keys. The deployer must be able to act as the runtime account and deploy
revisions. Limit image uploads to the chosen repository.
Use a supported common region. Before deploying, inspect the default Compute
service account for automatic Editor access. In a fresh project, resolve any
unnecessary grants with the project administrator. Recheck effective IAM
after changes propagate. Do not grant broader roles to work around a delay.

```bash
set -euo pipefail
umask 077
: "${PROJECT:?Set your dedicated project ID}"
: "${CALLER:?Set a single approved IAM member such as user or serviceAccount}"
REGION=us-central1
SERVICE=dataset-hub
DB=hub-snapshots
REPO=hub-images
SECRET=hub-config
RUNTIME="hub-runtime@$PROJECT.iam.gserviceaccount.com"
WORK=$(mktemp -d)
OWNER="$WORK/owner"
python -m service.setup deploy/registry.json "$OWNER"
gcloud services enable --project "$PROJECT" run.googleapis.com firestore.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com iam.googleapis.com
gcloud iam service-accounts create hub-runtime --project "$PROJECT"
gcloud firestore databases create --project "$PROJECT" --database "$DB" \
  --location "$REGION" --type firestore-native --delete-protection
gcloud iam roles create hubSnapshot --project "$PROJECT" --title "Hub snapshot transactions" \
  --permissions datastore.databases.get,datastore.entities.get,datastore.entities.create,datastore.entities.update \
  --stage GA
gcloud projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:$RUNTIME" \
  --role "projects/$PROJECT/roles/hubSnapshot" \
  --condition "expression=resource.name=='projects/$PROJECT/databases/$DB',title=OnlyHubDatabase" \
  --quiet --format=none
gcloud secrets create "$SECRET" --project "$PROJECT" --replication-policy=automatic \
  --data-file "$OWNER/config.json"
gcloud secrets add-iam-policy-binding "$SECRET" --project "$PROJECT" \
  --member "serviceAccount:$RUNTIME" --role roles/secretmanager.secretAccessor --format=none
gcloud artifacts repositories create "$REPO" --project "$PROJECT" \
  --repository-format=docker --location "$REGION"
```

Use a single approved caller. Verify its identity manually. The project member
must be an individual user or service account, with the appropriate member prefix. Never bind
`allUsers` or `allAuthenticatedUsers`. Only the hash configuration enters
Secret Manager. Transfer the two local key files separately to their intended
consumers through a secure facility. The directory also holds an unused local
SQLite database. Do not upload that database, the keys, or the working tree.
For a persistent setup, store the client credentials in a secure durable place.

## 2. Build from the 13 reviewed runtime inputs

Use Buildx for the commands below. Both runtime Dockerfiles use plain
`COPY` and set file modes before switching to UID/GID 10001. This avoids
the classic builder error `the --chmod option requires BuildKit`. Both
images must still contain only root-owned, mode 0444 application files.

On a disposable Linux host with the classic Docker builder and API 1.41,
run `HUB_TEST_LEGACY=1 bash deploy/check.sh` to reproduce the old failure
on a small offline control, then build the current images and exercise the
Firestore emulator and MCP client. The complete suite needs network access
for public images and wheels. It uses no cloud project. The API setting
tests Docker 20.10 compatibility on the installed engine, without installing
an obsolete daemon. Use `bash deploy/check.sh` for the normal BuildKit path.

The export command checks each selected file against the source manifest and
rejects links. Only the exported directory goes to Docker. Keep build caches,
registry configuration and credentials outside that directory. Use a clean
shell with the intended Docker credential helper and no shell tracing.

```bash
python3.12 -ISB verify.py
python3.12 -ISB deploy/context.py "$WORK/context"
REGISTRY="$REGION-docker.pkg.dev"
IMAGE="$REGISTRY/$PROJECT/$REPO/hub"
gcloud auth configure-docker "$REGISTRY"
docker buildx build --platform linux/amd64 --provenance=false --push \
  --tag "$IMAGE:$(git rev-parse --short=12 HEAD)" \
  --metadata-file "$WORK/built.json" "$WORK/context"
DIGEST=$(python3.12 -ISB -c 'import json,sys,re
s=json.load(open(sys.argv[1]))["containerimage.digest"]
assert re.fullmatch("sha256:[a-f0-9]{64}",s)
print(s)' "$WORK/built.json")
```

Save the source commit, manifest digest, image digest and selected numeric
secret version in the release record. Use the first secret version only for
the fresh setup below. Keep older versions available for rollback.

## 3. Deploy an IAM-protected service

```bash
NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
HOST="$SERVICE-$NUMBER.$REGION.run.app"
URL="https://$HOST"
CONFIG_VERSION=1
deploy_hub() {
  gcloud run deploy "$SERVICE" --project "$PROJECT" --region "$REGION" \
    --image "$IMAGE@$DIGEST" --service-account "$RUNTIME" \
    --invoker-iam-check --no-allow-unauthenticated \
    --min=0 --max=2 --concurrency=8 --cpu=1 --memory=512Mi --timeout=60s \
    --set-secrets="/etc/hub/config.json=$SECRET:$CONFIG_VERSION" \
    --set-env-vars="^@^HUB_STORE=firestore@HUB_PROJECT=$PROJECT@HUB_DATABASE=$DB@HUB_HOSTS=$HOST,candidate---$HOST@HUB_CONFIG=/etc/hub/config.json" \
    "$@"
}
deploy_hub
gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --format='yaml(status.url,status.traffic,status.latestReadyRevisionName)'
gcloud run services add-iam-policy-binding "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --member "$CALLER" --role roles/run.servicesInvoker --format=none
```

Check the service URLs in the Cloud Run console. Use the exact deterministic
hostname when available. If a different URL is issued, set `HOST` to that
verified hostname without a scheme, reset `URL` and redeploy before the first
test. Include only verified hostnames and the specific rollout tag. The CLI
flags above replace the full environment and secret set for this dedicated
service. Never apply them to an existing shared service.

## 4. Prove the boundary with the sample

Cloud Run checks a Google ID token in `X-Serverless-Authorization`. The app
checks its own read or publish bearer in `Authorization`. The service accepts
no browser Origin. The caller must support both headers and token renewal.
Use workload identity in automation with the untagged base service URL as
audience, including for tagged requests. No app key alone can invoke the cloud
service. For browser-assisted sign-in, see the [direct Google preview](google-reader.md) or [external issuer reader](oauth-reader.md).

First check that a request without IAM fails with 401 or 403. Then run the
following commands under the approved developer identity. Do not trace or log
the ID token. The developer token below is for a short local test only.

```bash
STATUS=$(curl -qsS -o /dev/null -w '%{http_code}' "$URL/health")
if [[ $STATUS != 401 && $STATUS != 403 ]]; then
  echo 'Unexpected anonymous access or incorrect URL' >&2
  exit 1
fi
gcloud auth print-identity-token > "$WORK/identity"
python - "$URL" "$WORK/identity" <<'PY'
import sys, httpx2
from pathlib import Path
auth = {"X-Serverless-Authorization": "Bearer " + Path(sys.argv[2]).read_text().strip()}
with httpx2.Client(headers=auth, trust_env=False, timeout=30) as h:
    assert h.get(sys.argv[1]+"/health").json() == {"ok": True}
    assert h.post(sys.argv[1]+"/mcp").status_code == 401
PY
python -m service.demo "$URL" "$OWNER" --identity-file "$WORK/identity" --seed
python -m service.demo "$URL" "$OWNER" --identity-file "$WORK/identity"
```

Run `--seed` once against an empty sample database. It publishes over HTTP
before the MCP read. Record the returned `dataset_version` and `provenance`.
All subsequent probes omit `--seed` and must return the same values.
The service health endpoint is a process check. An authenticated
version read also verifies database access. Confirm IAM policy and a denied
unapproved identity separately. Check the caller cannot publish with its read
key. Check structured query results and review logs for unexpected sensitive
content. Do not enable request-body or credential logging. Use opaque dataset
names because managed request logs may contain paths and query parameters.

## 5. Replace and roll back revisions

For the first rehearsal, deploy the same image to a new tagged revision.
For an upgrade, first verify a new build in a fresh directory and set
`DIGEST` and `CONFIG_VERSION`. Record the exact revision currently serving
100 percent. Stop on split traffic, a pending rollout or incompatible storage
changes. Refresh the developer ID token if it expires.

```bash
describe_hub() {
  gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" "$@"
}
# With no argument, print the sole serving revision if there are no tags.
# Otherwise verify the expected serving revision and optional candidate tag.
check_route() {
  describe_hub --format='json(metadata.generation,status.observedGeneration,status.conditions,status.traffic)' |
    python3.12 -ISB -c '
import json, sys
obj = json.load(sys.stdin)
status = obj["status"]
assert int(obj["metadata"]["generation"]) == int(status["observedGeneration"])
assert any(c["type"] == "Ready" and c["status"] == "True" for c in status["conditions"])
routes = status["traffic"]
live = [r for r in routes if r.get("percent", 0)]
assert len(live) == 1 and live[0]["percent"] == 100
revision = live[0]["revisionName"]
assert revision and (not sys.argv[1] or revision == sys.argv[1])
tags = [(r["tag"], r["revisionName"], r["url"]) for r in routes if r.get("tag")]
expected = [("candidate", sys.argv[2], sys.argv[3])] if sys.argv[2] else []
assert tags == expected
print(revision)' "${1:-}" "${2:-}" "https://candidate---$HOST"
}
OLD=$(check_route)
SUFFIX="test-$(date +%s)"
NEW="$SERVICE-$SUFFIX"
test "$NEW" != "$OLD"
deploy_hub --no-traffic --tag candidate --revision-suffix "$SUFFIX"
check_route "$OLD" "$NEW"
python -m service.demo "https://candidate---$HOST" "$OWNER" --identity-file "$WORK/identity"
```

Compare the tagged read with the original sample before proceeding. Keep
`OLD` and `NEW` in your deployment record. Stop if another operator is
changing the service. Use only one traffic change at a time.

```bash
switch_to() {
  gcloud run services update-traffic "$SERVICE" --project "$PROJECT" --region "$REGION" \
    --to-revisions="$1=100"
}
switch_to "$NEW"
check_route "$NEW" "$NEW"
python -m service.demo "$URL" "$OWNER" --identity-file "$WORK/identity"
```

After the untagged MCP query confirms the same version and provenance,
rehearse rollback on the disposable service. Verify the previous revision
again before removing the candidate tag.

```bash
check_route "$NEW" "$NEW"
switch_to "$OLD"
check_route "$OLD" "$NEW"
python -m service.demo "$URL" "$OWNER" --identity-file "$WORK/identity"
```

Only after a successful comparison, remove the tag and verify the final route.

```bash
gcloud run services update-traffic "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --remove-tags=candidate
check_route "$OLD"
```

### If a traffic change times out

Stop issuing changes. A client deadline can expire while Cloud Run finishes
the update. The service request timeout flag does not control the CLI wait.
Retain the original revision names. If the shell exited under `set -e`,
restore the variables and function definitions without rerunning setup,
seeding or deployment. Inspect the current state with this read-only command.

```bash
gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --format='yaml(metadata.generation,status.observedGeneration,status.conditions,status.traffic)'
```

- If the generations differ, readiness is pending or traffic is split,
  repeat only the read within your time limit. On failure, unexpected tags
  or an unresolved deadline, stop and inspect the deployment operation.
- When the intended revision has 100% and is ready, run the corresponding
  `check_route` and the untagged read-only MCP probe. Compare version and
  provenance. Do not repeat the traffic change or infer a successful query
  from the routing record.
- If the previous route remains, confirm that the operation ended and that
  no other change is running before deciding whether to retry. Record
  rollback as verified only after the old route and its MCP read both pass.

Check the tag resolves to the expected revision and the verified hostname
before sending credentials. Rollback changes traffic only. It cannot restore
previous rows. Preserve original inputs and back up the database separately.
During rotation, add a new numeric secret version, deploy and test it, remove
old traffic and tags, then retire obsolete credentials. Plan a replacement
revision with safe credentials instead of rolling back to a compromised key.

## Operations and costs

Monitor Cloud Run error rates, latency, concurrency, restarts, storage reads,
transaction conflicts, denied access and unexpected traffic. Keep zero minimum
instances for intermittent use. A two-instance maximum limits concurrency and
does not cap costs. Each data query reads a complete bounded document, and
writes can incur extra transaction reads and retries. Named Firestore databases
can incur charges even at low usage. Allow for compute, ingress policy, egress,
stored documents, backups, image storage, secrets and logs. Review the regional
pricing and budget before enabling APIs. When done with an isolated demo,
retire callers, service, images, secret versions, database and IAM resources
after verifying retention requirements. Database deletion protection requires
a deliberate separate decision. Remove the temporary identity file promptly.

See [Cloud Run authentication](https://cloud.google.com/run/docs/authenticating/service-to-service),
[secret versions](https://cloud.google.com/run/docs/configuring/services/secrets),
[traffic and rollback](https://cloud.google.com/run/docs/rollouts-rollbacks-traffic-migration),
[Firestore database access](https://cloud.google.com/firestore/docs/manage-databases),
[IAM permissions](https://cloud.google.com/firestore/docs/security/iam) and
[Firestore pricing](https://firebase.google.com/docs/firestore/pricing).

## Cloud Build preflight for an optional remote builder

The documented local Buildx flow needs no Cloud Build API. If using Cloud
Build in your own project, verify effective permissions before submitting
a build. Keep the same reviewed archive and pin the result by digest.

- Check the actual submitting account, project and region. Check
  `cloudbuild.builds.create`, `cloudbuild.builds.get` and
  `serviceusage.services.use` with the project's `testIamPermissions`
  method. If a quota project is configured, verify `serviceusage.services.use`
  on that project too. Confirm the active principal and enabled APIs, then
  repeat the checks after IAM propagation. Check `iam.serviceAccounts.actAs` on the chosen build identity
  with its own `testIamPermissions` method.
- Configure a keyless build account on the build itself. Check source
  object read permission on the temporary private bucket and Artifact
  Registry upload and download on the target repository. Keep runtime
  credentials and configuration out of the build. For Cloud Logging, give
  the dedicated builder only the additional Logs Writer role in the build
  project. Keep diagnostics to step names and error categories. Never print
  tokens, environment dumps or input data. Remove temporary grants after use.
- Confirm that the project's Google-managed Cloud Build service agent
  has `roles/cloudbuild.serviceAgent`. Check token access to the chosen
  build account with Policy Troubleshooter. Allow IAM changes to propagate.
  A successful upload only establishes access to staging. A generic
  CreateBuild permission denial cannot identify the missing permission.
  Before teardown, record only the denied method and permission from
  authorized audit metadata when available. Avoid broad role grants.

See [builder selection](https://docs.cloud.google.com/build/docs/securing-builds/configure-user-specified-service-accounts),
[access propagation](https://docs.cloud.google.com/iam/docs/access-change-propagation)
and [troubleshooting](https://docs.cloud.google.com/build/docs/troubleshooting).
