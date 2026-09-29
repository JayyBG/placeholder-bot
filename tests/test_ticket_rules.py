import os
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("FORTNITE_BASIC_TOKEN", "offline-test")
import lobby_bot


class TicketRulesTests(unittest.IsolatedAsyncioTestCase):
    async def ticket_query(self, playlist, version="1"):
        response = SimpleNamespace(status=200, json=AsyncMock(return_value={
            "payload": "test", "signature": "test", "serviceUrl": "test",
            "ticketType": "test",
        }))
        context = AsyncMock()
        context.__aenter__.return_value = response
        bot = object.__new__(lobby_bot.LobbyBot)
        bot.http = SimpleNamespace(get=Mock(return_value=context))
        with patch.object(lobby_bot, "FORTNITE_PLAYLIST_VERSION", version):
            await bot.get_ticket({"accountId": "test"}, "test", playlist, "ASIA", "")
        return parse_qs(urlsplit(bot.http.get.call_args.args[0]).query)

    async def test_requested_playlists_and_versions_are_preserved(self):
        for playlist in ("playlist_sunflowernobuildduo", "playlist_habanero_sunflower_squads"):
            for version in ("1", "2", "3"):
                with self.subTest(playlist=playlist, version=version):
                    query = await self.ticket_query(playlist, version=version)
                    self.assertTrue(query["bucketId"][0].endswith(f":{version}:ASIA:{playlist}"))
                    self.assertEqual(query["player.option.playlist"], [playlist])
                    self.assertEqual(query["player.option.linkCode"], [playlist])
