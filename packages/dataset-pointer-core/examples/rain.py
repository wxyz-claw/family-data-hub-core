"""All names and observations are invented."""

import json

from dataset_pointer_core import Binding, Dataset, Grant, MemoryStore

binding = Binding(
    "rain_lab", "demo_cloud", "gauge_blue", "sample", (("sample", str), ("mm", int))
)
dataset = Dataset(binding, MemoryStore())
publisher = Grant("rain_lab", frozenset({"publish"}))
reader = Grant("rain_lab", frozenset({"read"}))
payload = {
    "dataset": "rain_lab",
    "provider": "demo_cloud",
    "source": "gauge_blue",
    "sequence": 1,
    "rows": [{"sample": "A", "mm": 7}],
}
raw = json.dumps(payload).encode()
first = dataset.publish(publisher, raw, expected=None)
assert dataset.publish(publisher, raw, expected=None) == first
try:
    dataset.publish(publisher, b"{}", expected=first.version)
except ValueError:
    pass
else:
    raise AssertionError("Invalid input accepted")
assert dataset.read(reader) == first
print(json.dumps(first.provenance(), sort_keys=True))
