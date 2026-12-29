# Dataset Pointer Core

A local Python library for replacing a small, validated dataset in one step.
The rain gauge example uses invented observations. No service account, network
connection or runtime dependencies are needed.

## Try it

Use Python 3.12 or later in a clean environment. From an unpacked source distribution,
install the matching wheel and run the example and contracts.

```sh
python -m pip install --no-index --no-deps ../dataset_pointer_core-0.1.0a2-py3-none-any.whl
python examples/rain.py
python -m unittest discover -s tests
```

The example publishes one reading, retries it, rejects a malformed update,
then prints the last healthy version and its provenance.

## Contract

A binding declares one dataset, provider, source, primary key and exact columns.
A UTF-8 JSON object contains those three identifiers, a positive 63-bit
sequence number and a nonempty list of rows. Input and normalized payloads
are limited to 128 KiB. Columns accept exact strings or integers. Primary keys
must be unique and nonempty. Convert units and validate domain rules upstream.

Object keys are sorted for hashing. Row order and sequence are significant.
A version is the SHA-256 of the normalized bytes. An exact replay of the
current snapshot succeeds even after a lost response. A different snapshot
requires a higher sequence and the current version supplied as `expected`.
Use `None` for the first publication. Read the pointer before reconciling a
conflict. A stored snapshot is revalidated on each read.

The host authenticates the caller, constructs a dataset-specific `Grant`
and controls access to `Store`. Never accept grants from input JSON.
`read` and `publish` are separate actions. Source labels describe the
configured binding. They supply no independent proof of origin.

## Storage adapters

Use one stable binding per dataset within an isolated store. The reference
store is process-local, volatile and keeps only the current snapshot.
Implement `current(dataset)` and `commit(snapshot, expected=...)` for durable
storage. Atomically compare the prior version and publish the immutable bytes
with their pointer. Raise `Conflict` if the previous version differs. An
interruption can lose a response, so retry the identical request.

Subclass `Contract` in `tests/test_contract.py` with `make_store` set to
a factory returning a new adapter. Run the same suite against the same wheel
for each backend. Keep transport, identity, configuration and backend wiring
outside the library.

This local candidate has no release license selected. Distribution is pending review.

## Existing transactional publishers

For larger immutable datasets, use the pure decision functions on metadata.
Run pointer_decision under the same transaction that reads the pointer and
writes the next value. Pass the actual and proposed opaque version identifiers
alongside the full metadata objects. An exact replay returns REPLAY even if
the caller last saw an older version. A conflicting object at an existing
identity returns COLLISION. A mismatched expected pointer returns STALE.
After CREATE, call immutable_decision on the version history entry. Reuse
an identical entry, create an absent one and abort on a collision. Apply
the pointer and any related writes atomically. publication_status is only a
description of a successful operation relative to the initial read.

These pure functions do not parse domain data. The host must enforce
authorization, source ordering, schema verification, leases, transaction
isolation and recovery. The size and sequence rules above apply only to
the small JSON envelope interface.
