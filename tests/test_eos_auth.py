import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from eos_auth import exchange_epic_id_token


class EOSAuthTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, body, status=200):
        response = SimpleNamespace(status=status, json=AsyncMock(return_value=body))
        context = AsyncMock()
        context.__aenter__.return_value = response
        self.session = SimpleNamespace(post=Mock(return_value=context))
        return await exchange_epic_id_token(
            self.session, epic_id_token="test-id-token", basic_token="test-basic",
            deployment_id="test-deployment", proxy="http://localhost:8888")

    async def test_captured_exchange_and_proxy(self):
        identity = await self.exchange({"access_token": "private-test-token",
            "product_user_id": "test-player", "expires_in": 3599,
            "deployment_id": "test-deployment"})
        self.assertEqual(identity.product_user_id, "test-player")
        self.assertNotIn("private-test-token", repr(identity))
        kwargs = self.session.post.call_args.kwargs
        self.assertEqual(kwargs["data"]["external_auth_type"], "epicgames_id_token")
        self.assertEqual(kwargs["headers"]["Authorization"], "Basic test-basic")
        self.assertEqual(kwargs["proxy"], "http://localhost:8888")

    async def test_rejected_credentials_do_not_leak_response(self):
        with self.assertRaisesRegex(RuntimeError, "^EOS authentication HTTP 401$"):
            await self.exchange({"secret": "must-not-log"}, status=401)

    async def test_missing_identity_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "omitted"):
            await self.exchange({"access_token": "token"})

    async def test_wrong_deployment_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "different deployment"):
            await self.exchange({"access_token": "token", "product_user_id": "player",
                "deployment_id": "wrong", "expires_in": 3599})
