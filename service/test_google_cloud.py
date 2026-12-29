"""Two independent Firestore SDK clients, restricted to the local emulator."""

import asyncio
import os
import re
import time
import unittest
import uuid

from cryptography.fernet import Fernet
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore import AsyncClient
from hub_google_auth import FirestoreOneTimeClaims

from service.google_reader import encrypted_store


class GrantStorage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        endpoint = os.environ.get("FIRESTORE_EMULATOR_HOST", "")
        if not re.fullmatch(r"(?:127\.0\.0\.1|emulator):[0-9]{1,5}", endpoint):
            raise RuntimeError("Isolated emulator required")
        db = dict(project="demo-hub-" + uuid.uuid4().hex[:16], database="auth-test")
        self.clients = [
            AsyncClient(**db, credentials=AnonymousCredentials()) for _ in range(2)
        ]
        for client in self.clients:
            self.addCleanup(client.close)

    async def test_atomic_claims_across_workers(self):
        workers = [
            FirestoreOneTimeClaims(c, collection="redeemed_v1") for c in self.clients
        ]
        for purpose in ("idp-callback", "authorization-code", "refresh-token"):
            value = uuid.uuid4().hex
            expires = int(time.time()) + 300
            outcomes = await asyncio.gather(
                *(w.consume(purpose, value, expires) for w in workers)
            )
            self.assertCountEqual(outcomes, [True, False])
            self.assertFalse(await workers[0].consume(purpose, value, expires))
            self.assertFalse(await workers[1].consume(purpose, uuid.uuid4().hex, 0))

    async def test_encrypted_state_across_workers(self):
        key = Fernet.generate_key()
        first, second = (encrypted_store(client, key) for client in self.clients)
        marker = uuid.uuid4().hex
        args = dict(key="demo", collection="session")
        await first.put(**args, value={"marker": marker}, ttl=300)
        self.assertEqual(await second.get(**args), {"marker": marker})
        self.assertTrue(await second.delete(**args))
        self.assertIsNone(await first.get(**args))
