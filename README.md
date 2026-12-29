# Family Data Hub Core

Publish a small CSV or JSON dataset locally. Read the current snapshot and its
source, replay the same input safely, and keep the last good version when an
update fails. This preview runs on a trusted host. It has no hosted service,
account system or external data feeds.

## Try it from source

Use Python 3.12 on a POSIX host with SQLite 3.37 or newer. The examples use
invented garden and rain observations. Run the checks from the root of a
clean checkout. They need only the standard library.

```sh
python3.12 -ISB verify.py
python3.12 -ISB verify_recovery.py
```

Expect 10 pointer, 11 ingestion and 12 SQLite tests to pass, followed by a
separate interrupted-writer recovery check. The demos run automatically.
No installation, credentials or network connection are needed.

The garden example imports two rows, retries them as JSON and refuses an update
with a duplicate primary key. The earlier row set and its source remain readable.
To try your own schema, copy the example outside this verified directory before
editing its columns, key and feed. Changes inside the tree intentionally invalidate
the release manifest.

- [Dataset Hub Preview](packages/dataset-hub-preview/README.md) defines schemas and maps providers to feeds. It accepts CSV or the original JSON bytes, checks grants, exposes verified snapshots and reports normalized provenance.
- [Dataset Pointer Core](packages/dataset-pointer-core/README.md) validates the envelope and keys, identifies versions and decides replay, conflicts and conditional replacement. Both input formats use this package.

A host supplies authenticated grants and an isolated store. Choose MemoryStore for
one process or the SQLite reference for persistence across restarts. The host
remains responsible for domain validation and evidence of the original file. Direct callers of
the pointer library must check that stored sequences are integers before returning
snapshots. Python treats True and 1 as equal. The higher-level Hub enforces this
on both reads and writes.

## A durable local store

The optional [SQLite reference](reference/sqlite_store.py) runs on POSIX systems
with Python 3.12 and SQLite 3.37 or newer. It implements the same Store interface
as the in-memory example. The adapter and its tests live in this repository.
The two locally built wheels contain the generic packages. The adapter has no external dependency.
The [example](reference/demo.py) runs as part of verify.py.

Give each owner a separate, trusted local directory with mode 0700. Call
`SQLiteStore.create(directory)` once. Reopen the same file with
`SQLiteStore(directory)`. The adapter uses an owner-only file and rejects
an unrecognized schema, a missing file on reopen, links or shared permissions.
The demo uses a temporary directory that disappears on exit. For persistent use,
supply an existing private directory on local storage and keep it between runs.

A writer acquires a SQLite transaction, inserts an absent dataset or replaces
the exact expected version, and commits the payload and version together.
A conflict leaves the previous snapshot unchanged. A StoreBusy exception
means another connection held a lock. Reopen or reread before a bounded retry.
Each dataset retains its current version only.

The host authenticates the caller, selects the directory and issues grants.
Route requests through Hub. Keep the underlying store, directory and grant
creation inside trusted code. Never accept paths, grants or SQL from clients.
Separate owner directories require host isolation. Other processes under the
same operating-system account can access those files. The adapter cannot
protect against a malicious local owner or a compromised host. It provides no
encryption, remote service, backup, history, migration or multi-host locking.

Run the optional restart check from the root with the following command.

```sh
python3.12 -ISB verify_recovery.py
```

It starts three short-lived Python processes in sequence against one new
temporary database. The first commits version one. The second exits before
its transaction commits. The last checks the original digest and replay,
then commits and reopens version two. This tests process interruption on
a local filesystem. It cannot establish recovery from a disk or power failure.

## Reproduce the package check

Use a separate empty build directory. Build each package with Python 3.12,
uv 0.12.14, uv_build 0.12.14 and SOURCE_DATE_EPOCH=1704067200. Build offline,
then rebuild each wheel from its matching source distribution. Compare bytes.
Place just the two wheels and the two source archives in an empty directory.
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

## Provenance and maintenance

This source preview includes two Python packages and one optional reference
adapter. The package directories are the source of truth. The ingestion
package pins `dataset-pointer-core==0.1.0a2`. Both ingestion paths call
the same engine. Hosts supply authentication, bindings and storage through
the adapter interfaces. Keep application configuration, access rules and
data outside this repository.

[release-inputs.json](release-inputs.json) lists the SHA-256 of every other
tracked file and four optional local build outputs. Only the source is
distributed here. The package instructions assume locally built wheels.
The source and archive checks compare each module byte for byte. For an
independent integrity check, compare the manifest digest with a trusted
copy from the intended commit before running any code.

Change shared behavior in the package sources once. Update the package
version and consuming pin together when the package changes. Run the
contracts against the source and the rebuilt wheels. Review every added
path and digest before updating the manifest. The workflow checks a clean
checkout, rejects extra files and edited sources, and exercises interrupted
publication. It does not build or upload distributions. Downstream adapters
should pin the reviewed wheel digest and run the same contracts against it.

## License

The [MIT License](LICENSE) applies to all source and documentation in this
repository. The two package directories retain their original bytes so
the recorded builds can be reproduced. The earlier license-pending note
in the pointer package README predates this release. The root MIT license
supersedes that note. Include the copyright and permission notice with
redistributed copies or substantial portions, including local builds.
