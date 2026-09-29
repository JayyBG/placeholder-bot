"""Read-only rank display; never changes matchmaking tickets or rank data."""
import asyncio
from datetime import datetime, timezone
from urllib.parse import quote

HABANERO = 'https://fn-service-habanero-live-public.ogs.live.on.epicgames.com/api/v1/games/fortnite'
LINKS = 'https://links-public-service-live.ol.epicgames.com/links/api/fn/mnemonic/'
BASE_RANKS = [f'{tier} {division}' for tier in ('Bronze', 'Silver', 'Gold', 'Platinum', 'Diamond')
              for division in ('I', 'II', 'III')]
RANKS = {18: BASE_RANKS + ['Elite', 'Champion', 'Unreal'],
         22: BASE_RANKS + [f'{tier} {division}' for tier in ('Elite', 'Champion')
                          for division in ('I', 'II', 'III')] + ['Unreal']}


def date(value):
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result if result.tzinfo else None
    except (AttributeError, TypeError, ValueError):
        return None


def select_track(link, tracks, now):
    meta = link.get('metadata', {}) if isinstance(link, dict) else {}
    mode = meta.get('matchmakingV2', {})
    if mode.get('isRanked') is not True:
        return None
    rating = mode.get('ratingType')
    if not isinstance(rating, str) or not rating or not isinstance(tracks, list):
        return None
    matches = [t for t in tracks if isinstance(t, dict) and t.get('rankingType') == rating
               and t.get('gameId') == 'fortnite' and isinstance(t.get('trackguid'), str)
               and t.get('divisionCount') in RANKS and date(t.get('beginTime'))
               and date(t.get('endTime')) and date(t['beginTime']) <= now < date(t['endTime'])]
    return matches[0] if len(matches) == 1 else None


def account_rank(records, account_id, track):
    if not isinstance(records, list):
        return None, 'Unknown'
    matches = [r for r in records if isinstance(r, dict) and r.get('accountId') == account_id
               and r.get('trackguid') == track['trackguid']
               and r.get('rankingType') == track['rankingType']]
    if len(matches) != 1:
        return None, 'Unknown'
    row = matches[0]
    updated = date(row.get('lastUpdated'))
    division = row.get('currentDivision')
    if updated == datetime(1970, 1, 1, tzinfo=timezone.utc) and division == 0:
        return -1, 'Unranked'
    if not updated or not date(track.get('beginTime')) <= updated < date(track.get('endTime')):
        return None, 'Unknown'
    names = RANKS[track['divisionCount']]
    if type(division) is not int or not 0 <= division < len(names):
        return None, 'Unknown'
    return division, names[division]


async def lookup_party_rank(session, clients, playlist, *, proxy=None):
    unknown = {'label': 'Unknown', 'members': {}, 'checked': None,
               'note': 'Could not verify all ranks for this playlist.'}
    async def get(url, token):
        async with session.get(url, headers={'Authorization': f'Bearer {token}'},
                               proxy=proxy, timeout=10) as response:
            if response.status != 200:
                raise ValueError('Rank lookup unavailable')
            return await response.json(content_type=None)
    try:
        if len(clients) != 4:
            return unknown
        now = datetime.now(timezone.utc)
        token = clients[0].auth.access_token
        link, tracks = await asyncio.gather(
            get(LINKS + quote(playlist, safe=''), token),
            get(HABANERO + '/tracks/activeBy/' + quote(now.isoformat(), safe=''), token))
        track = select_track(link, tracks, now)
        if track is None:
            return {**unknown, 'note': 'Current ranked mode could not be verified.'}
        async def one(client):
            account_id = client.auth.account_id
            try:
                records = await get(HABANERO + '/trackprogress/' + quote(account_id, safe=''),
                                    client.auth.access_token)
                return account_id, account_rank(records, account_id, track)
            except Exception:
                return account_id, (None, 'Unknown')
        results = await asyncio.gather(*(one(c) for c in clients))
        members = {aid: rank[1] for aid, rank in results}
        if len(members) != 4 or any(rank[0] is None for _, rank in results):
            return {**unknown, 'members': members, 'checked': now.strftime('%H:%M UTC')}
        highest = max((rank for _, rank in results), key=lambda r: r[0])
        return {'label': highest[1], 'members': members, 'checked': now.strftime('%H:%M UTC'),
                'note': 'Highest account rank for this mode; opponent ranks are not confirmed.'}
    except Exception:
        return unknown
