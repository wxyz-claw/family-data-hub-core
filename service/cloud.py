"""A single-document Firestore transaction per snapshot, in a dedicated database."""

import hashlib
from dataclasses import asdict

from dataset_pointer_core import Conflict, Snapshot
from google.cloud import firestore


def _snapshot(doc, dataset):
    if not doc.exists:
        return None
    row = doc.to_dict()
    if (
        type(row) is not dict
        or set(row) != {"dataset", "version", "sequence", "payload"}
        or row["dataset"] != dataset
        or type(row["sequence"]) is not int
        or type(row["payload"]) is not bytes
        or len(row["payload"]) > 131072
        or row["version"] != hashlib.sha256(row["payload"]).hexdigest()
    ):
        raise Conflict("Stored snapshot failed verification")
    return Snapshot(**row)


class FirestoreStore:
    """Use only through Hub with an authenticated grant and validated catalog."""

    def __init__(self, client):
        self.client = client

    def _ref(self, dataset):
        return self.client.collection("hub_current_v1").document(dataset)

    def current(self, dataset):
        return _snapshot(self._ref(dataset).get(timeout=10), dataset)

    def commit(self, snapshot: Snapshot, *, expected: str | None):
        ref = self._ref(snapshot.dataset)

        @firestore.transactional
        def publish(tx):
            current = _snapshot(ref.get(transaction=tx, timeout=10), snapshot.dataset)
            if (current.version if current else None) != expected:
                raise Conflict("Pointer changed")
            tx.set(ref, asdict(snapshot))

        try:
            publish(self.client.transaction(max_attempts=5))
        except ValueError as exc:
            # The SDK reports exhausted transaction retries as ValueError.
            raise RuntimeError("Transaction unavailable") from exc
