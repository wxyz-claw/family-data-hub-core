"""Run during one Python process. All observations are invented."""

import json

from dataset_pointer_core import Grant, MemoryStore
from dataset_hub_preview import Catalog, Definition, Hub, Source

schema = Definition("garden", "plot", (("plot", str), ("sprouts", int)))
feed = Source("garden", "seed_club", "tray_a")
hub = Hub(Catalog((schema,), (feed,)), MemoryStore())
writer = Grant("garden", frozenset({"publish"}))
reader = Grant("garden", frozenset({"read"}))
sample = b"plot,sprouts\nnorth,7\nsouth,3\n"
first = hub.ingest(writer, feed, sample, sequence=1, expected=None)
document = (
    b'{"dataset":"garden","provider":"seed_club","source":"tray_a",'
    b'"sequence":1,"rows":[{"plot":"north","sprouts":7},'
    b'{"plot":"south","sprouts":3}]}'
)
assert hub.ingest_json(writer, feed, document, expected=None) == first
retry = hub.ingest(writer, feed, sample, sequence=1, expected=None)
if retry != first:
    raise RuntimeError("Unexpected replay")
try:
    hub.ingest(
        writer, feed, b"plot,sprouts\nnorth,4\nnorth,9\n",
        sequence=2, expected=first.version,
    )
except ValueError:
    print("Duplicate plot rejected")
else:
    raise RuntimeError("Invalid update accepted")
current = hub.read(reader, "garden")
if current != first:
    raise RuntimeError("Previous healthy version was lost")
print(json.dumps(json.loads(current.payload)["rows"], sort_keys=True))
print(json.dumps(hub.provenance(reader, "garden"), sort_keys=True))
