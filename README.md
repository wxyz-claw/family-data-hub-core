# Family Data Hub Core

Run your own small data hub on a laptop or in your Google Cloud project. Define
a table, publish a CSV or JSON snapshot and query it from an MCP client or an
HTTP application. Keep the last valid version through a bad upload or a restart.

The service runs on Python 3.12. Use SQLite for local work and a dedicated
Firestore database on [Cloud Run](docs/cloud-run.md). Each instance serves one
trusted owner. Read and publication credentials are separate. MCP exposes
four read-only tools. The service persists snapshots in the store you select.

A [live Cloud Run test](docs/cloud-run.md#what-the-live-test-verified) verified
HTTP publication to Firestore and queries through the official MCP client on
the first revision. Traffic moved to a second revision. The post-switch query,
rollback and browser OAuth remain unverified in that deployment.

For browser-assisted sign-in, choose one reader per client configuration.
Both options expose the four read tools and keep uploads on the IAM-protected
service.

| Reader | Owner login | What to install |
| --- | --- | --- |
| [Direct Google preview](docs/google-reader.md) | Google Web OAuth client in your own project | Separate reader image and encrypted grant database |
| [External issuer](docs/oauth-reader.md) | Your existing OAuth authorization server | The base image with pinned verification keys |

The Google preview has synthetic SDK tests. Verify a real browser, Google
consent, IAM and ingress on a disposable deployment before using personal data.

## Run the sample

Use a POSIX system with SQLite 3.37 or later. Run these commands in Bash from
the repository root. Keep the environment and generated state outside the
checkout. The installer downloads the pinned public dependencies.

```bash
set -euo pipefail
umask 077
WORK=$(mktemp -d)
python3.12 -m venv "$WORK/venv"
source "$WORK/venv/bin/activate"
python -m pip install --only-binary=:all: --require-hashes -r service/requirements.txt
python -m pip check
export PYTHONPATH="$PWD/packages/dataset-pointer-core/src:$PWD/packages/dataset-hub-preview/src:$PWD"
export PYTHONDONTWRITEBYTECODE=1
PORT=$(python -c 'import socket
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    print(s.getsockname()[1])')
export PORT HUB_DIR="$WORK/owner" HUB_STORE=sqlite HUB_HOSTS="127.0.0.1:$PORT"
URL="http://$HUB_HOSTS"
export HUB_CONFIG="$HUB_DIR/config.json"
python -m service.setup deploy/registry.json "$HUB_DIR"
python -m service &
SERVER=$!
trap 'kill "$SERVER" 2>/dev/null || true' EXIT
curl -qfsS --noproxy '*' --retry 10 --retry-connrefused --retry-delay 1 "$URL/health"
kill -0 "$SERVER"
python -m service.demo "$URL" "$HUB_DIR" --seed
```

Use the URL in `$URL` for this session. The sample publishes three invented rain observations over HTTP. The official
MCP client lists the tools, selects northern samples and requests the first
row. Expect `{"sample":"A","mm":7}`, a continuation cursor and provenance
with sequence 1 and count 3. Omit `--seed` for read-only use. To check restart
recovery in the same shell, run the following commands.

```bash
kill "$SERVER"
wait "$SERVER" || true
python -m service &
SERVER=$!
curl -qfsS --noproxy '*' --retry 10 --retry-connrefused --retry-delay 1 "$URL/health"
kill -0 "$SERVER"
python -m service.demo "$URL" "$HUB_DIR"
```

Keep the same directory if you want the store to persist. Stop the server
before leaving the shell. For long-lived use, choose a private directory on
stable storage before initialization. The setup command refuses to overwrite
an existing directory. The sample keys grant access to every configured
dataset. Give an MCP client only its read key. Never paste keys into a prompt,
a URL, a source file or a client log.

## Bring your own data

1. Copy [the registry](deploy/registry.json) **outside** this checkout. Choose
   opaque dataset, provider and feed names, a primary key and ordered columns
   of type `str` or `int`. Use lowercase identifiers. The header order matters.
2. Initialize a new owner directory with your registry. Each dataset has one
   table named `rows`. A provider may supply distinct feeds. A trusted adapter
   may implement `Provider.fetch(source)` in [the service](service/domain.py).
   The supplied upload adapter accepts bytes and never follows a client URL.
3. Use HTTPS outside loopback. Send `Authorization: Bearer <key>` on every data
   call. The configuration contains SHA-256 digests of random 256-bit keys.
   Narrow `read` and `publish` lists in each access entry as needed. An empty
   or invalid configuration prevents startup. Changing bindings or schema on
   existing data requires an explicit migration. Keep an original source copy.

### API and MCP

| Operation | HTTP | MCP |
| --- | --- | --- |
| Process liveness | GET `/health` | |
| Allowed schemas, including empty feeds | GET `/v1/datasets` | `list_datasets` |
| Schema and current source | GET `/v1/datasets/{dataset}` | `get_dataset` |
| Version digest, sequence and count | GET `/v1/datasets/{dataset}/version` | `get_dataset_version` |
| Read rows | GET or POST `/v1/datasets/{dataset}/tables/rows` | `query_dataset` |
| Publish a snapshot | PUT `/v1/datasets/{dataset}/snapshot` | |

In private mode, connect a Streamable HTTP client to `/mcp` with the read key in the HTTP
authorization header. The [sample client](service/demo.py) accepts an optional
identity token file for Cloud Run. Use only a trusted service origin you
control. Clients must support setting headers. Browser origins are rejected.

For HTTP GET, pass `limit` and `cursor` as query parameters. For HTTP POST,
send the final three options below as JSON. MCP takes the full object.

```json
{
  "dataset": "rain_lab",
  "table": "rows",
  "where": {"zone": "north"},
  "select": ["sample", "mm"],
  "limit": 1
}
```

All filter values must match the column types exactly. Rows keep input order.
Page size defaults to 20 and ranges from 1 to 100. Use `next_cursor` as
`cursor` with the same filters and projection until it is null. A change to
the snapshot or query invalidates a cursor. Restart from page one on conflict.
A cursor is a position hint. Every request repeats authorization.

On first upload send `If-None-Match: *`. To replace, supply the current
64-character version in double quotes as `If-Match` and increase the sequence.
For CSV send `Content-Type: text/csv` and `X-Sequence: 1` on the initial
request. For JSON, omit that header and send an intact UTF-8 envelope with
`Content-Type: application/json`. This example replays the sample CSV.

```json
{
  "dataset":"rain_lab","provider":"demo_cloud","source":"gauge_blue","sequence":1,
  "rows":[{"sample":"A","mm":7,"zone":"north"},{"sample":"B","mm":3,"zone":"south"},{"sample":"C","mm":11,"zone":"north"}]
}
```

An identical replay succeeds even after a lost response. Read the current
version before retrying a conflict. Missing preconditions yield 428, bad
inputs 400, missing credentials 401, denied grants 403, missing snapshots 404,
conflicts 409 and oversized uploads 413. Retry a 503 with bounded backoff.
Queries read one current snapshot. Raw and normalized payloads each have a
128 KiB limit. The digest covers normalized content, binding and sequence.
It cannot authenticate the origin of a file. The host owns that responsibility.

## Verify and operate

```bash
python3.12 -ISB verify.py
python3.12 -ISB verify_recovery.py
python -B -m unittest -v service.test_service service.test_oauth
# On a disposable Linux runner with Docker
bash deploy/check.sh
```

The first two checks use only the standard library. They cover 33 contracts
and a writer process interrupted before commit. The service suite adds HTTP,
official MCP clients and grant isolation. The container suite uses an isolated
Firestore emulator and replaces the running service before querying again.
It creates no cloud resources. Read [design and maintenance](docs/architecture.md)
and the [Cloud Run runbook](docs/cloud-run.md) before deploying.

## License

The [MIT License](LICENSE) covers all project source and documentation here.
The two original dataset package directories retain the original bytes for reproducible builds.
The license-pending note in the pointer package README predates the root
license. The root license supersedes that note. Include it with redistributed
copies or substantial portions. Runtime dependencies retain their own licenses.
