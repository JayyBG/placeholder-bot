import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from party_rank import account_rank, lookup_party_rank, select_track


NOW = datetime(2026, 9, 26, tzinfo=timezone.utc)
TRACK = dict(gameId='fortnite', trackguid='current', rankingType='ranked-reload',
             beginTime='2026-08-01T00:00:00Z', endTime='2026-12-01T00:00:00Z', divisionCount=22)
LINK = {'metadata': {'matchmakingV2': {'isRanked': True, 'ratingType': 'ranked-reload'}}}


def record(**overrides):
    return dict(dict(accountId='a', trackguid='current', rankingType='ranked-reload',
                     currentDivision=9, lastUpdated='2026-09-25T12:00:00Z'), **overrides)


class RankTests(unittest.TestCase):
    def test_track_matches_playlist_and_current_season_only(self):
        self.assertEqual(select_track(LINK, [TRACK], NOW), TRACK)
        for tracks in ([dict(TRACK, rankingType='ranked-br')], [TRACK, TRACK],
                       [dict(TRACK, divisionCount=101)], [dict(TRACK, endTime='2026-09-01T00:00:00Z')]):
            self.assertIsNone(select_track(LINK, tracks, NOW))

    def test_divisions_and_unranked(self):
        self.assertEqual(account_rank([record()], 'a', TRACK), (9, 'Platinum I'))
        self.assertEqual(account_rank([record(currentDivision=0)], 'a', TRACK), (0, 'Bronze I'))
        self.assertEqual(account_rank([record(currentDivision=0, lastUpdated='1970-01-01T00:00:00Z')],
                                      'a', TRACK), (-1, 'Unranked'))
        self.assertEqual(account_rank([record(currentDivision=21)], 'a', TRACK), (21, 'Unreal'))

    def test_unknown_is_not_bronze_or_unranked(self):
        for rows in ([], [record(accountId='other')], [record(trackguid='old')],
                     [record(currentDivision=22)], [record(currentDivision=True)],
                     [record(lastUpdated=None)], [record(lastUpdated='2025-01-01T00:00:00Z')]):
            self.assertEqual(account_rank(rows, 'a', TRACK), (None, 'Unknown'))


class LookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_members_needed_and_no_cross_mode_guessing(self):
        clients = [SimpleNamespace(auth=SimpleNamespace(account_id=str(i), access_token='secret'))
                   for i in range(4)]
        broken = set()
        class Session:
            def get(self, url, **kwargs):
                if '/mnemonic/' in url:
                    body = LINK
                elif '/activeBy/' in url:
                    body = [TRACK]
                else:
                    aid = url.rsplit('/', 1)[-1]
                    body = [] if aid in broken else [record(accountId=aid, currentDivision=9+int(aid))]
                context = AsyncMock()
                context.__aenter__.return_value = SimpleNamespace(status=200, json=AsyncMock(return_value=body))
                return context
        # Fix time so this test doesn't silently expire with the season.
        from unittest.mock import patch
        with patch('party_rank.datetime') as clock:
            clock.now.return_value = NOW
            clock.fromisoformat.side_effect = datetime.fromisoformat
            clock.side_effect = datetime
            result = await lookup_party_rank(Session(), clients, 'playlist')
            self.assertEqual(result['label'], 'Diamond I')
            broken.add('3')
            result = await lookup_party_rank(Session(), clients, 'playlist')
            self.assertEqual(result['label'], 'Unknown')
            self.assertEqual(result['members']['0'], 'Platinum I')
