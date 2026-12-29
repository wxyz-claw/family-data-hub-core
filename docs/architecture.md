# Design decisions and maintenance

## Decision 1. One publication engine

A trusted host binds each dataset to one provider feed and an ordered schema.
The [ingestion package](../packages/dataset-hub-preview/README.md) normalizes
CSV and accepts intact JSON bytes, preserving duplicate-field detection. It
depends on [the pointer package](../packages/dataset-pointer-core/README.md)
at exactly 0.1.0a2. The pointer package owns normalized content identity,
validation, replay, sequence ordering and conditional publication. The service
calls these packages directly. No second implementation is bundled.

The `Provider` protocol supplies raw input to a trusted ingestion call after
authorization. An adapter can map a validated identity to a file or a remote
feed. Keep network destinations, credentials, source-specific transformations,
domain rules and retries inside host-controlled code. Avoid incorporating a row
or API parameter into a URL, filesystem path, SQL statement or access grant.
An adapter can also implement `Store.current` and `Store.commit`. Hold the
conditional comparison and replacement in one transaction. A caller can
lose a response after a successful commit. Replay identical bytes before
choosing another version.

Regression evidence includes exact CSV/JSON replays, duplicate-field rejection,
no movement on invalid publications, concurrent writers, retries after a lost
reply, integer metadata validation and restart after an interrupted transaction.
Python treats boolean true and integer one as equal. The Hub checks exact
sequence types before comparing snapshots. Run the same pointer contracts
against each adapter, including the [emulator](../service/test_cloud.py).

## Decision 2. Bound the data and the query

Each dataset contains one current table. Both raw and normalized inputs are
limited to 128 KiB. The server reads the full verified snapshot and applies
equality filters before projection and pagination. It binds the cursor to
the version, filters and projection. Editing a cursor can choose another
offset within an already allowed result. It grants no new permission.

A single Firestore document holds the payload and version under
`hub_current_v1/{dataset}`. Competing commits must match the expected version
inside the database transaction. SQLite uses a transaction in a private
owner directory. The current snapshot includes normalized source provenance.
Original file evidence, history, backups and large analytical datasets are
outside this contract. Revisit this design before adding multiple tables,
high write contention or larger objects. Plan a migration with a new storage
format and cross-version recovery tests.

## Decision 3. Separate the read path from publication

HTTP and MCP call the same application methods. MCP is stateless and
read-only. The host checks the exact hostname, rejects browser origins
and installs request-scoped grants for authenticated calls. A dataset-specific
grant is checked before storage access. Discovery lists only allowed bindings.
MCP errors are sanitized and tool results are structured. Treat all returned
values as untrusted data. The tests use both modern discovery and legacy
initialization, verify that read and publish keys differ, and run concurrent
clients with disjoint permissions.

The private Cloud Run service requires platform IAM plus an application credential.
A single administrative owner controls the service. A key represents a set of
permissions, with no per-user identity or delegated login. Rotation requires
a new configuration and process restart. Keep the trusted host and database
dedicated. Other processes under the same operating-system identity can
access local state. Local SQLite files have no application-level encryption.

## Decision 4. Delegate owner sign-in

An optional [OAuth reader](oauth-reader.md) runs the same query engine with
a distinct identity, configuration and HTTPS audience. The official MCP SDK
provides protected resource discovery and bearer authentication. The reader
pins the issuer, public signing keys, owner and registered clients. It checks
access-token type, exact audience, expiry and the read scope before installing
request-local permissions. No REST routes are mounted. Configure its service
account for document reads only. Keep the writer behind Cloud Run IAM.

The authorization server handles login, consent, redirect validation, PKCE,
refresh and grant revocation. The reader never exchanges authorization codes
or accepts an identity token. Offline verification trades an issuer request
on each tool call for a bounded delay after revocation. Test key rotation,
client isolation, cutoff times, missing scope and renewed tokens with the
synthetic issuer. Revisit the design if immediate revocation without a
configuration rollout becomes a requirement.

## Decision 5. Separate direct Google login from the writer

The optional [Google reader](google-reader.md) runs one embedded authorization
server for a single pre-registered MCP client. The server uses FastMCP's
Google provider, keeps the upstream identity scope separate from the MCP
read scope and pins the owner subject and both audiences. Neither the
external-issuer reader nor the writer loads this optional dependency set.

The shared `hub-google-auth` package provides the exact request checks,
atomic redemption and owner checks. An application supplies its own
profile, owner policy and claim collection. Before changing this package,
test all consumers with the same built wheel. Keep one implementation.
A storage client-side read followed by an unconditional delete cannot
enforce single use across replicas. The reader uses a Firestore create
precondition on a digest before callback, code and refresh redemption.
The SDK handles consent cookies and client PKCE. Rotation rechecks the
owner and never retries token issuance.

The optional image imports the same module bytes verified inside the
wheel. Each SDK upgrade must repeat the synthetic client, expired access,
consent binding, duplicate redemption, grant recovery and emulator tests.
Review upstream hooks and the storage adapter before changing version pins.

## Maintenance and evidence

The two original dataset package versions are frozen to preserve existing consumer hashes.
Applications should consume the exact reviewed wheel or the matching source
from a pinned commit. A future change to a package must update its version,
consumer pins, dependency evidence and the shared adapter tests. Review
existing behavior against the candidate with synthetic data before switching
consumers. Do not fork the decision functions into host code.

The source manifest includes every other tracked file and six expected
local outputs. Build products and credentials stay outside Git. Independently
authenticate the release commit and manifest digest before executing checks.
Review the file allowlist and every changed digest before updating the
manifest. New runtime inputs also require changes to the export allowlist
and Dockerfile. Only a trusted reviewer should refresh dependencies or base
image digests. Preserve the exact source commit, test counts, assembled image
digest, configuration version and fallback revision with each deployment.

Regenerate the Linux dependency lock with uv 0.12.14 in a separate clean
environment. Inspect upstream changes and licenses. The lock includes wheel
hashes across supported platforms for the selected dependency versions.

```bash
uv pip compile --no-config --default-index https://pypi.org/simple \
  --no-header --no-annotate --generate-hashes --python-version 3.12 \
  --python-platform x86_64-manylinux_2_28 --only-binary :all: \
  -o service/requirements.txt service/requirements.in
```

For the optional image repeat the same command with
`service/google-requirements.in` and `service/google-requirements.txt`.
The independent lock keeps the base profile small.

Run the source checks and isolated container job after updating the lock.
The service image copies only the approved module files. The separate test
image adds synthetic examples and tests. The emulator and service communicate
over an internal network without publishing host ports. CI never deploys.

## Reproduce the package check

Use a separate empty build directory. Build each package with Python 3.12,
uv 0.12.14, uv_build 0.12.14 and SOURCE_DATE_EPOCH=1704067200. Build offline,
then rebuild each wheel from its matching source distribution. Compare bytes.
Place just the three wheels and the three source archives in an empty directory.
Pass that directory as the only argument to verify.py. It verifies source paths
and hashes, archive members, wheel identity, the examples and all 33 contracts.

Run this on the clean source export, outside any version-control checkout.
Set `empty_dir` to the path of an empty directory, run
`git archive HEAD | tar -xf - -C "$empty_dir"` and change to that directory.
Use a machine with the stated build tools already available. The temporary
output directory is printed so it can be inspected.

```sh
set -eu
work=$(mktemp -d)
export SOURCE_DATE_EPOCH=1704067200
export UV_PYTHON_DOWNLOADS=never
mkdir "$work"/out
for package in packages/*; do
    build="$work/$(basename "$package")"
    uv build --offline --no-index --python "$(command -v python3.12)" \
        --wheel --sdist --out-dir "$build" "$package"
    mkdir "$build/unpacked"
    python3.12 -ISB -m tarfile --filter data -e "$build"/*.tar.gz "$build/unpacked"
    uv build --offline --no-index --python "$(command -v python3.12)" \
        --wheel --out-dir "$build/again" "$build"/unpacked/*
    cmp "$build"/*.whl "$build"/again/*.whl
    cp "$build"/*.whl "$build"/*.tar.gz "$work/out/"
done
python3.12 -ISB verify.py "$work/out"
printf '%s\n' "$work/out"
```
