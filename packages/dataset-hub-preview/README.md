# Local dataset ingestion preview

Try a complete CSV import with two invented garden observations. The demo
prints the rows and their registered source, rejects a duplicate key and
confirms that the previous healthy version still reads back.

This is an offline development preview. Use a clean Python 3.12 environment
with both reviewed wheels delivered in the same directory. From the unpacked
preview source, run the following commands.

```sh
python -m pip install --no-index --find-links ../wheels dataset-hub-preview==0.1.0.dev1
python examples/garden.py
python -m unittest discover -s tests
```

## Using another source

Declare a Definition with a dataset name, primary key and ordered pairs of
column names and Python types. Use str for text and int for decimal integers.
Register one Source per dataset. A provider may have multiple feeds. Each
provider and feed pair must be unique. A trusted host chooses the Source and
Grant after authenticating a caller. Never build those from untrusted rows.

Pass UTF-8 CSV bytes to Hub.ingest with a positive sequence and the previously
read version. Use None for the first publication. The header must match the
schema in order. Empty batches, repeated keys and unexpected columns fail.
Both input CSV and the normalized JSON snapshot are limited to 128 KiB.
The pointer engine owns content hashing, version comparisons, row checks,
grant enforcement and atomic publication. Hub.read returns a verified
snapshot. Hub.provenance returns its source, sequence, count and version.
The digest identifies the normalized snapshot. Different CSV line endings
can produce the same version. An authenticated upstream identity and proof
of the original file remain the responsibility of the trusted adapter.

MemoryStore is process-local. A production Store must implement atomic
conditional replacement, isolation and strict metadata types. If concurrent
writers race, reread after Conflict and retry only the intended input.
Use separate store namespaces for separate owners. No network server,
persistent backend or account system is included.

## Using the same feed with JSON

The host authenticates the caller before issuing a Grant. It supplies the
registered Source, independently of the payload. Use ingest_json to pass
an intact UTF-8 object containing dataset, provider, source, sequence
and rows. The parser rejects duplicate fields. Keep the sequence as a
positive JSON integer. For example, the following call replays the
equivalent CSV in examples/garden.py without writing a second version.

~~~python
document = (
    b'{"dataset":"garden","provider":"seed_club","source":"tray_a",'
    b'"sequence":1,"rows":[{"plot":"north","sprouts":7},'
    b'{"plot":"south","sprouts":3}]}'
)
assert hub.ingest_json(writer, feed, document, expected=None) == first
~~~

The two inputs must agree on row order and exact column types. The
recorded digest covers the normalized envelope. It cannot establish
who produced the original file. Both paths reject non-integer sequence
metadata returned by a storage adapter. The host must enforce access
to each namespace and ensure atomic pointer replacement.
