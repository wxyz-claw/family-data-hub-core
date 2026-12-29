"""Replay the core's nine storage contracts through the actual Firestore SDK."""

import os
import re
import sys
import unittest
import uuid
from pathlib import Path

from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore

from service.cloud import FirestoreStore

sys.path.insert(0, str(Path("packages/dataset-pointer-core/tests").resolve()))
import test_contract  # noqa: E402


class Emulator(test_contract.Contract):
    def make_store(self):
        # A new project namespace per test. No ADC or cloud fallback, even for a typo.
        endpoint = os.environ.get("FIRESTORE_EMULATOR_HOST", "")
        if not re.fullmatch(r"(?:127\.0\.0\.1|emulator):[0-9]{1,5}", endpoint):
            raise RuntimeError("A local emulator is required")
        client = firestore.Client(
            project="demo-hub-" + uuid.uuid4().hex[:12],
            database="hub-local",
            credentials=AnonymousCredentials(),
        )
        self.addCleanup(client.close)
        return FirestoreStore(client)


if __name__ == "__main__":
    unittest.main()
