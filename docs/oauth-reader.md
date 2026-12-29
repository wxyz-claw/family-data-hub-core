# Owner sign-in for a read-only MCP endpoint

For Google login without operating a separate issuer, see the optional
[direct Google reader](google-reader.md).

Use this profile when a Streamable HTTP client can open an authorization
page and send a single OAuth bearer token. The existing [private service](cloud-run.md)
keeps its application keys, Cloud Run IAM and upload API. Deploy a **second
instance of the same image** with an independent read-only identity. Give it
only the dataset schemas you want to share. It exposes two routes.

- `GET /.well-known/oauth-protected-resource/mcp` returns public RFC 9728 metadata.
- `/mcp` requires a valid owner access token on every request. It exposes
  four read tools. The REST API, key fallback and health endpoint are absent.

There are two administrative prerequisites. You need an OAuth authorization
server that can federate Google login and issue resource-bound JWT access
tokens. You also need a way for your client to reach the reader. This project
does not operate an identity service. It never receives the Google client
secret, browser password, authorization code or refresh token. An ordinary
Google sign-in ID token cannot be used as the API access token.

## 1. Configure your authorization server

Use a dedicated tenant or realm. The issuer must be an exact HTTPS URL with
a path such as `https://login.example.invalid/realm`, or a canonical root
with a trailing slash. Use its exact issuer string throughout. Serve
authorization server metadata with authorization and token endpoints and
S256 support. Choose one stable HTTPS reader URL ending in `/mcp` before
registration. Use its exact value for the resource and audience.

1. In your own Google Cloud project, configure the Google Auth Platform
   consent screen. Restrict sign-in to the intended owner or organization.
   Create a web client for **the authorization server's Google identity
   provider callback**. Copy that provider's precise HTTPS callback, with
   no wildcard. Keep the Google client credentials at the authorization
   server. Request only the identity scopes needed for login.
2. Enable Google as an upstream identity provider. Restrict account linking,
   disable uncontrolled self-registration and check the owner's identity
   with an administrator. Record the subject assigned by the issuing realm
   to that owner. Use the subject, never an email address. Use a stable
   subject across the approved clients.
3. Register each MCP client with its own client ID and exact HTTPS redirect
   URI obtained from the client. This second callback belongs to the MCP
   client. Require authorization code flow, PKCE S256, state and owner
   consent. Disable password and implicit grants. Do not enable anonymous
   dynamic registration. Choose clients supporting pre-registration.
4. Define the `datasets:read` scope. Require the exact resource in both
   authorization and token requests, including refresh where supported.
   Restrict each registered client to the audience and scope. Sign short-lived
   access tokens using RS256. Supply only the trusted issuer's public signing
   keys to the reader. Require issuer-side refresh rotation, reuse detection,
   grant revocation and a session policy appropriate for the owner. Access
   token expiry does not set the lifetime of the owner's refresh grant.

The reader accepts RFC 9068 `at+jwt` tokens with `client_id`. It also accepts
the Keycloak access-token shape with JOSE type `JWT`, signed claim
`typ=Bearer` and `azp`. If both client fields exist, they must match.
The signed payload must have the exact `iss`, owner `sub`, sole resource
`aud`, a nonempty `jti`, integer `iat` and `exp`, and a space-delimited
`scope` containing `datasets:read`. The reader checks expiry and optional
`nbf`. Additional scopes grant no privileges.

For [Keycloak](https://www.keycloak.org/securing-apps/mcp-authz-server),
configure the dedicated resource server client, exact `resource_url` and
client audience mapper described in the provider guide. Check the feature
status for your version. The resource-indicators feature is experimental
in current guidance. The default account audience and unrelated audiences
must be removed. Check that the actual access token has only the reader
audience before rollout. An issuer that ignores resource indicators cannot
provide this profile's full contract. No vendor-specific client, live realm
or Google login is certified by the synthetic tests.

## 2. Create a separate reader configuration

Work outside the repository in a private directory. The following shape is
illustrative. Replace all example values. Obtain the public verification key
from a trusted administrator after verifying the issuer and its signing-key
fingerprints. The service does no network key discovery. Include only the
public JWK fields shown, optionally adding `key_ops` with the sole value
`verify`. Never include a signing key or an application key.

```json
{
  "datasets": [
    {
      "dataset": "rain_lab", "provider": "demo_cloud", "feed": "gauge_blue",
      "key": "sample", "columns": {"sample":"str", "mm":"int", "zone":"str"}
    }
  ],
  "oauth": {
    "resource": "https://reader.example.invalid/mcp",
    "issuer": "https://login.example.invalid/realm",
    "owner_subject": "replace-with-realm-subject",
    "clients": {"replace-with-client-id": ["rain_lab"]},
    "keys": [
      {"kty":"RSA", "use":"sig", "alg":"RS256", "kid":"replace-with-key-id",
       "n":"replace-with-base64url-public-modulus", "e":"AQAB"}
    ],
    "max_access_seconds": 600,
    "issued_after": 0,
    "revoked_ids": []
  }
}
```

The reader configuration rejects an `access` list. The private application
rejects an `oauth` block. Each registered client gets its own allowlist of
configured datasets. Keep the binding and column types identical to the
writer's. The issuer cannot grant access to a dataset omitted here.

## 3. Run a separate reader on Cloud Run

Start with the project, region, digest, named database and registry from the
[Cloud Run guide](cloud-run.md). These optional resources can cost money.
Do not run the commands against an unrelated project. Set `READER_HOST` to
the exact host portion of the approved resource URL. Use a separate runtime
service account without any inherited data roles. One custom role needs only
`datastore.entities.get` with the same database condition as the private
deployment. Firestore IAM is database-wide. Keep each owner's database
isolated. Only the reader's configuration secret is accessible to this identity.

```bash
set -euo pipefail
: "${READER_CONFIG:?Set an external file path}"
: "${READER_HOST:?Set the exact reader hostname}"
READER=dataset-reader
READER_SA="$READER@$PROJECT.iam.gserviceaccount.com"
gcloud iam service-accounts create "$READER" --project "$PROJECT"
gcloud iam roles create hubSnapshotReader --project "$PROJECT" \
  --title "Hub document reader" --permissions datastore.entities.get --stage GA
gcloud projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:$READER_SA" \
  --role "projects/$PROJECT/roles/hubSnapshotReader" \
  --condition "expression=resource.name=='projects/$PROJECT/databases/$DB',title=ReadHubDatabase" \
  --quiet --format=none
gcloud secrets create hub-reader-config --project "$PROJECT" \
  --replication-policy=automatic --data-file "$READER_CONFIG"
gcloud secrets add-iam-policy-binding hub-reader-config --project "$PROJECT" \
  --member "serviceAccount:$READER_SA" --role roles/secretmanager.secretAccessor --format=none
gcloud run deploy "$READER" --project "$PROJECT" --region "$REGION" \
  --image "$IMAGE@$DIGEST" --service-account "$READER_SA" \
  --invoker-iam-check --no-allow-unauthenticated --min=0 --max=2 \
  --concurrency=8 --cpu=1 --memory=512Mi --timeout=60s \
  --set-secrets="/etc/hub/reader.json=hub-reader-config:1" \
  --set-env-vars="HUB_MODE=oauth-reader,HUB_STORE=firestore,HUB_PROJECT=$PROJECT,HUB_DATABASE=$DB,HUB_HOSTS=$READER_HOST,HUB_CONFIG=/etc/hub/reader.json"
```

This initial deployment is private. It will not accept a single application
bearer through the Cloud Run IAM gate. Choose an ingress arrangement before
connecting a browser-capable client.

- Keep IAM and use a trusted HTTPS front end that authenticates to **this
  reader only** with `X-Serverless-Authorization`, preserves the OAuth
  `Authorization` header and delivers the exact configured Host. Check
  Host routing through Cloud Run before using this option. Do not trust
  forwarded headers from a caller.
- Alternatively, after an explicit exposure review, permit internet invocation
  of the separate reader alone. This makes the challenge and discovery
  reachable. The application still enforces the signed access token. Use an
  isolated service with a fixed OAuth profile, limit requests and costs, and
  verify that no unauthenticated call returns data. Do not open the private
  service. If the platform cannot separate these boundaries, keep IAM and
  use the private two-header client.

Before changing reader ingress, confirm the deployed configuration version
and image digest, block direct write permissions, and verify that the REST
API and `/health` return 404 at the application boundary. Use a TCP startup
probe. Never switch a reachable reader to the private profile or roll back to
a revision that predates the reader mode. Browser origins are rejected by
the MCP resource. The browser signs in at the issuer. The MCP client sends
the API requests.

## 4. Connect, revoke and rotate

Give the pre-registered MCP client its client ID and the exact reader URL.
Select Streamable HTTP and OAuth. The first unauthenticated request must
return 401 with a `WWW-Authenticate` resource metadata link. Follow the
issuer's login and consent screen. Check that `list_datasets` shows only
allowed feeds. A valid token missing the read scope returns 403. A wrong
subject, audience, client, signature or expired token returns 401. An
unconfigured client gets no automatic registration.

Test the setup with synthetic rows first. Revoke the grant at the issuer and
confirm refresh fails. Offline access token verification means an existing
token can still work until it expires. For faster revocation remove the client,
set `issued_after` to a Unix timestamp to reject tokens issued at or before
that time, or add a specific token ID to `revoked_ids`. Publish a new secret
version and replace every reachable reader revision, including tags. For an
emergency, close ingress first. To rotate signing keys, pin the old and new
public keys, roll out, switch issuance and remove the old key after access
tokens expire. A compromised key should be removed immediately. Verify no
old revision is still routable.

Run `python -B -m unittest -v service.test_oauth` in the quickstart environment.
It uses the official MCP SDK client, an in-process ASGI reader and a mock
authorization server with temporary keys. No outbound request or real login
is needed. Review the [MCP authorization specification](https://modelcontextprotocol.io/specification/latest/basic/authorization)
and the [Google identity provider setup](https://www.keycloak.org/docs/latest/server_admin/)
for your chosen versions.
