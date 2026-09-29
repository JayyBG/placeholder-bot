import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault('FORTNITE_BASIC_TOKEN', 'offline-test')
import lobby_bot
from party_control import shutdown_aware_party_class


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_ticket_expiry_does_not_renew(self):
        run = lobby_bot.MMRun('recovery-test', 4, 'playlist_squads', 'EU', '',
                              party_accounts=[{'accountId': 'leader'}])
        run.party = SimpleNamespace(intact=lambda: True)
        bot = object.__new__(lobby_bot.LobbyBot)
        bot.update_status = AsyncMock()
        async def expired(*args, **kwargs):
            run.eos_retryable = True
            return False
        try:
            with patch('lobby_bot.run_eos_account', side_effect=expired) as queue, \
                 patch.multiple(lobby_bot, MM_TRANSPORT='eos', MM_PERSISTENT_POOL=True,
                                MM_ERROR_RETRY_DELAY=0.001):
                await bot.run_account(None, run, {'accountId': 'leader'})
            # No renewal: an expiry stops after a single attempt.
            self.assertEqual(queue.await_count, 1)
        finally:
            await lobby_bot._release_account('leader', run.run_id)

    async def test_no_retry_when_party_is_broken(self):
        run = lobby_bot.MMRun('broken-test', 4, 'playlist_squads', 'EU', '',
                              party_accounts=[{'accountId': 'leader'}])
        run.party = SimpleNamespace(intact=lambda: False)
        bot = object.__new__(lobby_bot.LobbyBot)
        bot.update_status = AsyncMock()
        async def expired(*args, **kwargs):
            run.eos_retryable = True
            return False
        try:
            with patch('lobby_bot.run_eos_account', side_effect=expired) as queue, \
                 patch.multiple(lobby_bot, MM_TRANSPORT='eos', MM_PERSISTENT_POOL=True):
                await bot.run_account(None, run, {'accountId': 'leader'})
            self.assertEqual(queue.await_count, 1)
        finally:
            await lobby_bot._release_account('leader', run.run_id)

    async def test_shutdown_suppresses_only_expected_cleanup_errors(self):
        class BaseParty:
            async def refresh_squad_assignments(self):
                self.client._party_shutdown = self.begin_shutdown
                raise self.failure
        party = shutdown_aware_party_class(SimpleNamespace(ClientParty=BaseParty))()
        party.client = SimpleNamespace(_party_shutdown=False)
        party.failure = RuntimeError('Session is closed')
        party.begin_shutdown = True
        await party.refresh_squad_assignments()
        party.client._party_shutdown = False
        party.begin_shutdown = False
        with self.assertRaises(RuntimeError):
            await party.refresh_squad_assignments()
        party.client._party_shutdown = False
        party.begin_shutdown = True
        party.failure = ValueError('unexpected failure')
        with self.assertRaises(ValueError):
            await party.refresh_squad_assignments()
