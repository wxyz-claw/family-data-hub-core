"""A trusted process selects an owner root and grants. All rows are invented."""

from pathlib import Path
from tempfile import TemporaryDirectory

from dataset_hub_preview import Catalog, Definition, Hub, Source
from dataset_pointer_core import Grant

from reference.sqlite_store import SQLiteStore


def demo():
    # The caller controls neither these grants nor the path. The host supplies both.
    feed = Source("garden", "seed_club", "tray_a")
    schema = Definition("garden", "plot", (("plot", str), ("sprouts", int)))
    catalog = Catalog((schema,), (feed,))
    writer = Grant("garden", frozenset({"publish"}))
    reader = Grant("garden", frozenset({"read"}))
    with TemporaryDirectory() as temp:
        owner = Path(temp).resolve()
        hub = Hub(catalog, SQLiteStore.create(owner))
        first = hub.ingest(
            writer, feed, b"plot,sprouts\n001,7\n", sequence=1, expected=None
        )
        del hub
        restarted = Hub(catalog, SQLiteStore(owner))
        assert restarted.read(reader, "garden") == first
        try:
            restarted.ingest(
                writer,
                feed,
                b"plot,sprouts\n001,8\n001,9\n",
                sequence=2,
                expected=first.version,
            )
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid update accepted")
        assert restarted.read(reader, "garden") == first
        print(
            "Retained after restart and invalid update",
            restarted.provenance(reader, "garden"),
        )


if __name__ == "__main__":
    demo()
