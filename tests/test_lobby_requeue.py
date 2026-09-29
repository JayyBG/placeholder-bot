import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("FORTNITE_BASIC_TOKEN", "offline-test")

import aiohttp
import lobby_bot


class FakeSocket:
    def __init__(self, message):
        self.message = message
        self.closed = False

    async def receive(self):
        return self.message

    async def close(self):
        self.closed = True

    def exception(self):
        return RuntimeError("simulated disconnect")


class RequeueTests(unittest.IsolatedAsyncioTestCase):
    async def run_cycle(self, message, persistent=True, churn=True):
        run = lobby_bot.MMRun("test-run", 1, "test-playlist", "EU", "")
        run.ticket_barrier = SimpleNamespace(wait=AsyncMock())
        run.ws_barrier = SimpleNamespace(wait=AsyncMock())
        sockets = []

        async def connect(*args, **kwargs):
            socket = FakeSocket(message)
            sockets.append(socket)
            if len(sockets) == 2:
                run.stop_event.set()
            return socket

        bot = object.__new__(lobby_bot.LobbyBot)
        bot.http = SimpleNamespace(ws_connect=AsyncMock(side_effect=connect))
        bot.mm_ssl_context = None
        bot.authenticate_device = AsyncMock(return_value="test-token")
        bot.get_ticket = AsyncMock(return_value={
            "payload": "test-payload", "signature": "test-signature",
            "ticketType": "test", "serviceUrl": "wss://example.invalid",
        })
        bot.update_status = AsyncMock()

        with patch.multiple(lobby_bot, MM_TRANSPORT="legacy", MM_CHURN=churn,
                            MM_PERSISTENT_POOL=persistent,
                            MM_REQUEUE_DELAY=0.001, MM_ERROR_RETRY_DELAY=0.001):
            await asyncio.wait_for(
                bot.run_account(None, run, {"accountId": "offline-test-account"}),
                timeout=1,
            )

        expected_cycles = 2 if persistent else 1
        self.assertEqual(bot.get_ticket.await_count, expected_cycles)
        self.assertEqual(run.requeues, expected_cycles - 1)
        run.ticket_barrier.wait.assert_awaited_once()
        run.ws_barrier.wait.assert_awaited_once()
        self.assertTrue(all(socket.closed for socket in sockets))
        self.assertNotIn("offline-test-account", lobby_bot._ACCOUNT_CLAIMS)

    async def test_server_close_requeues(self):
        for kind in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
            with self.subTest(kind=kind):
                await self.run_cycle(SimpleNamespace(type=kind))

    async def test_socket_error_retries_even_in_hold_mode(self):
        await self.run_cycle(SimpleNamespace(type=aiohttp.WSMsgType.ERROR), churn=False)

    async def test_match_and_play_requeue(self):
        for event in ({"payload": {"matchId": "test-match"}},
                      {"name": "Play", "payload": {}}):
            with self.subTest(event=event):
                await self.run_cycle(SimpleNamespace(
                    type=aiohttp.WSMsgType.TEXT, data=json.dumps(event)))

    async def test_nonpersistent_run_does_not_requeue(self):
        await self.run_cycle(SimpleNamespace(type=aiohttp.WSMsgType.CLOSE),
                             persistent=False)


if __name__ == "__main__":
    unittest.main()
