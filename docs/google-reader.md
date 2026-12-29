# Google sign-in for one MCP reader

This optional preview uses a single Google Web
OAuth client and an embedded FastMCP authorization server. The released
two-header service and external-issuer reader have separate entry points.
Choose the direct profile only for a client supporting a pre-registered
public client ID, an exact HTTPS redirect, S256, resource indicators and
Streamable HTTP. No dynamic registration or client metadata fetch is enabled.

## Reproduce the synthetic check

Use Linux x86-64 with Python 3.12 from the repository root. Keep the
environment outside the checkout and start from a verified release commit.

```bash
set -euo pipefail
umask 077
WORK=$(mktemp -d)
python3.12 -ISB verify.py
python3.12 -m venv "$WORK/env"
source "$WORK/env/bin/activate"
python -m pip install --only-binary=:all: --require-hashes -r service/google-requirements.txt
python -m pip check
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/packages/dataset-pointer-core/src:$PWD/packages/dataset-hub-preview/src:$PWD/packages/hub-google-auth/src:$PWD"
python -B -m unittest -v service.test_google_reader
```

The tests substitute Google, use encrypted memory storage and model
atomic claims. They exercise the cookie-bound consent form, denied grants,
code redemption, revocation, a replacement worker and an official MCP
client that signs in through a simulated browser, queries a synthetic
table and automatically refreshes on expiry. A separate test covers a
Google response with no refresh grant. The cloud factory boots with an
anonymous test double. Run `bash deploy/check.sh` on a disposable Linux
Docker host for two additional Firestore emulator tests with separate
SDK clients. These tests cannot verify real browser policies, provider
approval, Cloud Run ingress, IAM or live database behavior.

## Set up your own identity

1. Choose an isolated reader host. In Google Auth Platform, select the
   intended audience, restrict test users and create a Web OAuth client.
   Register only `https://reader.example.invalid/auth/callback`, replacing
   the host with your own. Keep the client secret in your own secret manager.
   Only `openid` goes upstream. Google decides the lifetime of the upstream
   grant, including any shorter testing-mode limits.
2. Verify the owner's Google subject with an existing trusted OIDC process
   checking issuer, signature, client audience, expiry and nonce. Do not
   accept a submitted email or use first-login enrollment. Keep the
   verified subject private.
3. Assign one downstream client ID and exactly one HTTPS callback supplied by
   the MCP client. The server requires the exact reader URL in authorization,
   code and refresh requests. It advertises `datasets:read`. A different
   client needs a separate profile with separate keys and state.
4. Generate independent high-entropy signing and Fernet keys in a private
   secret-management process. Use at least 32 random bytes for signing
   encoded as unpadded base64url and a valid Fernet key for encryption.
   Never paste tokens into logs, command arguments or configuration examples.

Use this JSON shape as an external file. All placeholders are invalid
until you replace them. Include only bindings the client may read. Keep
schemas aligned with the writer.

```json
{
  "resource": "https://reader.example.invalid/mcp",
  "client_id": "sample-reader",
  "redirect": "https://client.example.invalid/done",
  "google_audience": "replace",
  "google_secret": "replace",
  "owner_subject": "replace",
  "signing_key": "replace",
  "storage_key": "replace",
  "issued_after": 0,
  "datasets": [{
    "dataset": "rain_lab", "provider": "demo_cloud", "feed": "gauge_blue",
    "key": "sample", "columns": {"sample":"str", "mm":"int", "zone":"str"}
  }]
}
```

## Cloud Run isolation and deployment gate

Use a separate Cloud Run service and a dedicated keyless service account.
Never expose the ingestion service. Use two dedicated named Firestore
databases in your project. On the snapshot database grant only
`datastore.entities.get`. For the separate authorization state database
only, authorize get, create, update and delete on documents. Apply
database-specific IAM conditions, check inherited roles and verify the
reader cannot write snapshots. Grant Secret Manager accessor solely on
the reader configuration. Account for the costs of an additional service,
state database, secret, requests and cleanup.

Before any live traffic, configure project-approved request log exclusions
for this dedicated reader. OAuth authorization and callback URLs can
contain sensitive query strings. Disable HTTP tracing, reverse proxy
request capture, body logging and credential logging. Verify exclusions
with synthetic parameters. Retain safe operational metrics. Configure an
expiry policy for `redeemed_v1.expires_at` and separately check encrypted
state retention and cleanup. The pinned key-value backend reports an
unstable interface. Qualify it against an isolated database before rollout.

## Build the dedicated reader image

Use a dedicated project, regional repository and trusted Docker builder
from the [Cloud Run guide](cloud-run.md). This image omits the writer
entry point and uses a separate dependency lock. Check the source before
building. Send only the 12 reviewed files to the builder. Inspect the
result locally with `bash deploy/check.sh` before a real rollout. The
push and deployment commands below incur charges.

```bash
: "${PROJECT:?Set your dedicated project}" "${REGION:?Set the region}" "${REPO:?Set the repository name}"
: "${WORK:?Set the private directory outside the checkout}"
python3.12 -ISB deploy/context.py --google-reader "$WORK/reader"
REGISTRY="$REGION-docker.pkg.dev"
IMAGE="$REGISTRY/$PROJECT/$REPO/google-reader"
gcloud auth configure-docker "$REGISTRY"
docker buildx build --platform linux/amd64 --provenance=false --push \
  --tag "$IMAGE:$(git rev-parse --short=12 HEAD)" \
  --metadata-file "$WORK/reader-build.json" "$WORK/reader"
DIGEST=$(python3.12 -ISB -c 'import json, sys, re
digest=json.load(open(sys.argv[1]))["containerimage.digest"]
assert re.fullmatch("sha256:[a-f0-9]{64}", digest)
print(digest)' "$WORK/reader-build.json")
READER_IMAGE_BY_DIGEST="$IMAGE@$DIGEST"
```

## Configure a dedicated Cloud Run reader

Use a new project or isolated test environment for the first deployment.
The following assumes an existing snapshot database and configuration
prepared as above. Choose new names for this service, state database,
roles and configuration secret. Diagnose inherited roles before granting
access. Use an explicit numeric secret version. Keep secret material
outside the checkout and shell history.

```bash
: "${DATA_DB:?Set the snapshot database}" "${CONFIG_FILE:?Set the external config path}"
READER=google-reader
AUTH_DB=reader-auth
READER_SECRET=reader-config
CONFIG_VERSION=1
READER_SA="$READER@$PROJECT.iam.gserviceaccount.com"
NUMBER=$(gcloud projects describe "$PROJECT" --format="value(projectNumber)")
READER_HOST="$READER-$NUMBER.$REGION.run.app"
gcloud iam service-accounts create "$READER" --project "$PROJECT"
gcloud firestore databases create --project "$PROJECT" --database "$AUTH_DB" \
  --type firestore-native --location "$REGION" --delete-protection
gcloud iam roles create hubReadSnapshot --project "$PROJECT" --title "Read snapshots" \
  --permissions datastore.entities.get --stage GA
gcloud iam roles create hubReadGrant --project "$PROJECT" --title "Manage reader grants" \
  --permissions datastore.entities.get,datastore.entities.create,datastore.entities.update,datastore.entities.delete --stage GA
bind_db() {
  gcloud projects add-iam-policy-binding "$PROJECT" \
    --member "serviceAccount:$READER_SA" --role "projects/$PROJECT/roles/$1" \
    --condition "expression=resource.name=='projects/$PROJECT/databases/$2',title=Only$1" \
    --quiet --format=none
}
bind_db hubReadSnapshot "$DATA_DB"
bind_db hubReadGrant "$AUTH_DB"
gcloud secrets create "$READER_SECRET" --project "$PROJECT" \
  --replication-policy=user-managed --locations "$REGION" --data-file "$CONFIG_FILE"
gcloud secrets add-iam-policy-binding "$READER_SECRET" --project "$PROJECT" \
  --member "serviceAccount:$READER_SA" --role roles/secretmanager.secretAccessor --format=none
```

Check that your configured resource equals `https://$READER_HOST/mcp`,
the registered upstream callback uses this same origin, and the service
account can read only the designated secret and databases. Keep all
service invocations private initially.

```bash
set -eu
gcloud run deploy "$READER" --project "$PROJECT" --region "$REGION" \
  --image "$READER_IMAGE_BY_DIGEST" --service-account "$READER_SA" \
  --command python --args=-m,service.google_reader \
  --invoker-iam-check --no-allow-unauthenticated \
  --min=0 --max=1 --max-instances=1 --timeout=60s --cpu=1 --memory=512Mi \
  --set-secrets="/etc/hub/reader.json=$READER_SECRET:$CONFIG_VERSION" \
  --set-env-vars="HUB_MODE=google-reader,HUB_STORE=firestore,HUB_PROJECT=$PROJECT,HUB_DATABASE=$DATA_DB,HUB_AUTH_DATABASE=$AUTH_DB,HUB_HOSTS=$READER_HOST,HUB_CONFIG=/etc/hub/reader.json"
```

A single-bearer internet client cannot cross the initial IAM gate directly.
Use a separately authorized trusted front end that injects the Cloud Run
identity only for this service, preserves the exact configured Host and
OAuth Authorization header and limits traffic. Check the ingress choices
in [the reader guide](oauth-reader.md). Never make the writer public.
Route the discovery URLs, `/authorize`, `/consent`, `/auth/callback`,
`/token` and `/mcp` to the same reader. Preserve secure cookies and
the browser's same-origin consent form POST. Verify the public challenges
and metadata are reachable with no data returned before sign-in. Register
the MCP URL and preassigned client ID, select OAuth, sign in and approve
the intended reader. Confirm no anonymous data, no registration or write
routes and no cross-account access. Before accepting real data, verify
two-replica single-use claims for callback, code and refresh, real Google
consent and restart recovery using fabricated rows in a test environment.

## Revocation and rollback

Stop ingress first in an emergency. Revoke the application at Google,
advance `issued_after` to a trusted Unix timestamp and replace all
revisions and tags. Rotate signing credentials and require reauthorization.
Use fresh state when rotating encryption keys. Retire old configuration
versions and state per your retention policy. Roll back only to a compatible
reader with trusted credentials. A traffic change cannot undo a leaked
credential or restore state. The private writer has its own release cycle. Revoke obsolete grants, remove obsolete secrets and retire the separate auth database only after reviewing retention and deletion protection.
