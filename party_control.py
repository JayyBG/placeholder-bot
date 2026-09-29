"""Real Fortnite parties backed by persistent fortnitepy/XMPP clients."""
import asyncio
import os
import re


# Optional profile metadata, not credentials, identity, or eligibility controls.
# Older fortnitepy indexes these fields even when Epic omits them.
OPTIONAL_PROFILE_FIELDS = (
    'name', 'email', 'failedLoginAttempts', 'numberOfDisplayNameChanges',
    'ageGroup', 'headless', 'country', 'lastName', 'preferredLanguage',
    'canUpdateDisplayName', 'tfaEnabled', 'emailVerified', 'minorVerified',
    'minorExpected', 'minorStatus',
)


class PartyError(RuntimeError):
    """An error safe to display in Discord (never includes authentication data)."""


def describe_failure(exc, stage):
    """Only allow structured status/code metadata, never server messages or URLs."""
    current = exc
    seen = set()
    while id(current) not in seen:
        seen.add(id(current))
        if isinstance(getattr(current, 'status', None), int):
            break
        cause = current.__cause__ or current.__context__
        if cause is None:
            break
        current = cause
    parts = [stage]
    status = getattr(current, 'status', None)
    if isinstance(status, int) and 100 <= status <= 599:
        parts.append(f'HTTP {status}')
    else:
        parts.append(type(current).__name__)
    code = getattr(current, 'message_code', None)
    if isinstance(code, str) and re.fullmatch(r'errors\.[a-zA-Z0-9_.]{1,180}', code):
        parts.append(code)
    route = getattr(current, 'route', None)
    # Service class names distinguish authentication, GraphQL and party requests.
    if route is not None and not isinstance(route, str):
        parts.append(type(route).__name__)
    if isinstance(current, KeyError):
        # Keys can also be account IDs or tokens. Only disclose known schema keys.
        schema_keys = set(OPTIONAL_PROFILE_FIELDS) | {
            'authIds', 'type', 'id', 'accountId', 'externalAuthId',
            'externalAuths', 'myAccount', 'access_token', 'refresh_token',
            'expires_at', 'expires_in', 'displayName', 'members', 'meta',
            'revision', 'config', 'connections', 'role', 'connection',
        }
        if current.args and isinstance(current.args[0], str) and current.args[0] in schema_keys:
            parts.append(f'missing field: {current.args[0]}')
    tb = current.__traceback__
    if tb:
        while tb.tb_next:
            tb = tb.tb_next
        parts.append(f'{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno} '
                     f'({tb.tb_frame.f_code.co_name})')
    return ' | '.join(parts)


def make_device_auth(lib, account):
    class PartyDeviceAuth(lib.DeviceAuth):
        async def ios_authenticate(self, priority=0):
            # Do not let the library invent a birth date for corrective actions.
            # Surface Epic's error so account setup can be completed by its owner.
            return await self.client.http.account_oauth_grant(
                auth=f'basic {self.ios_token}',
                data={'grant_type': 'device_auth', 'device_id': self.device_id,
                      'account_id': self.account_id, 'secret': self.secret, 'token_type': 'eg1'},
                priority=priority)
    options = {}
    basic = os.getenv('FORTNITE_BASIC_TOKEN', '').strip()
    if basic:
        options['ios_token'] = basic
    return PartyDeviceAuth(device_id=account['deviceId'], account_id=account['accountId'],
                           secret=account['secret'], **options)


def use_rest_account_lookup(client):
    """Adapt the login-only GraphQL lookup using the library's REST endpoint.

    fortnitepy 3.6.9 expects myAccount.externalAuths during _login. Its
    EpicGamesGraphQL endpoint returns 404; the REST method already supplies
    the external-auth records that ClientUser understands. Keep real failures
    visible and scope the replacement to this party client's HTTP instance.
    """
    original_external_auths = client.http.account_get_external_auths_by_id
    original_account = client.http.account_get_by_user_id

    async def account_profile(user_id, *args, **kwargs):
        data = await original_account(user_id, *args, **kwargs)
        if user_id != client.auth.account_id:
            return data
        if not isinstance(data, dict) or data.get('id') != user_id:
            raise PartyError('Account REST lookup returned a missing or mismatched account identity.')
        # Unknown stays None; do not invent profile or verification values.
        return {**dict.fromkeys(OPTIONAL_PROFILE_FIELDS), **data}

    async def rest_external_auths(user_id, **kwargs):
        records = await original_external_auths(user_id, **kwargs)
        if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
            raise PartyError('Account REST lookup returned an unexpected external-auth response.')
        normalized = []
        for record in records:
            item = dict(record)
            platform = item.get('type')
            if not isinstance(platform, str) or not platform:
                raise PartyError('Account external-auth record is missing its platform type.')
            if item.get('accountId', user_id) != user_id:
                raise PartyError('Account external-auth record belongs to a different account.')
            item['accountId'] = user_id
            ids = item.get('authIds')
            if not ids:
                # fortnitepy's extra-metadata parser always indexes authIds[0].
                ids = [{'id': item.get('externalAuthId'), 'type': platform}]
            if not isinstance(ids, list) or any(not isinstance(a, dict) for a in ids):
                raise PartyError('Account external-auth record has an invalid authIds field.')
            item['authIds'] = [dict(a, id=a.get('id'), type=a.get('type') or platform) for a in ids]
            normalized.append(item)
        return normalized

    async def external_auths(**kwargs):
        records = await rest_external_auths(client.auth.account_id, **kwargs)
        return {'myAccount': {'externalAuths': records}}

    client.http.account_get_by_user_id = account_profile
    client.http.account_get_external_auths_by_id = rest_external_auths
    client.http.account_graphql_get_clients_external_auths = external_auths


def resolve_members(accounts, selections):
    selected = []
    for value in selections:
        value = value.strip()
        matches = [a for a in accounts if a['accountId'] == value]
        if not matches:
            matches = [a for a in accounts
                       if a.get('accountName', '').casefold() == value.casefold()]
        if len(matches) != 1:
            raise PartyError('Choose an account from autocomplete; names must be unique.')
        selected.append(matches[0])
    if len(selected) != 4 or len({a['accountId'] for a in selected}) != 4:
        raise PartyError('Choose four different accounts: one leader and three members.')
    return selected


def shutdown_aware_party_class(lib):
    class ManagedParty(lib.ClientParty):
        async def refresh_squad_assignments(self, *args, **kwargs):
            if getattr(self.client, '_party_shutdown', False):
                return
            try:
                return await super().refresh_squad_assignments(*args, **kwargs)
            except Exception as exc:
                # Also cover an update that was already in flight when close began.
                closing = getattr(self.client, '_party_shutdown', False)
                missing = (getattr(exc, 'status', None) == 404 and
                           getattr(exc, 'message_code', None) ==
                           'errors.com.epicgames.social.party.party_not_found')
                closed_session = isinstance(exc, RuntimeError) and str(exc) == 'Session is closed'
                if closing and (missing or closed_session):
                    return
                raise
    return ManagedParty


def load_party_library():
    try:
        import fortnitepy
    except ImportError as exc:
        missing = exc.name or 'a party dependency'
        raise PartyError(
            f'Party support could not load {missing}. Restart using the project .venv '
            '(.venv/bin/python bot.py). If it is missing there, install requirements.txt '
            'with that same Python interpreter.'
        ) from None
    return fortnitepy


class FortniteParty:
    def __init__(self, accounts, *, library=None):
        self.accounts = accounts
        self.library = library or load_party_library()
        self.clients = []
        self.tasks = []
        self.id = None
        self.stage = 'initializing party clients'

    async def _step(self, stage, operation):
        self.stage = stage
        try:
            return await operation
        except PartyError:
            raise
        except Exception as exc:
            raise PartyError(describe_failure(exc, stage)) from None

    async def _start_client(self, client):
        task = asyncio.create_task(client.start())
        self.tasks.append(task)
        ready = asyncio.create_task(client.wait_until_ready())
        try:
            done, _ = await asyncio.wait([task, ready], return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                task.result()
                raise PartyError('A party account disconnected during login.')
            await ready
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)

    async def open(self, playlist, region):
        lib = self.library
        allowed = {a['accountId'] for a in self.accounts}

        async def confirm(request):
            if request.user.id in allowed:
                await request.confirm()
            else:
                await request.reject()

        for account in self.accounts:
            client = lib.Client(
                auth=make_device_auth(lib, account),
                default_party_config=lib.DefaultPartyConfig(
                    privacy=lib.PartyPrivacy.PRIVATE, max_size=4,
                    cls=shutdown_aware_party_class(lib)),
            )
            use_rest_account_lookup(client)
            client.add_event_handler('party_member_confirm', confirm)
            self.clients.append(client)
        # Sequential startup keeps partial failures easy to clean up.
        for index, client in enumerate(self.clients):
            role = 'leader' if index == 0 else f'member {index}'
            await self._step(f'logging in {role}', self._start_client(client))
        leader = self.clients[0]
        self.id = leader.party.id
        await self._step('opening leader party', leader.party.set_privacy(lib.PartyPrivacy.PUBLIC))
        for index, client in enumerate(self.clients[1:], 1):
            await self._step(f'joining member {index}', client.join_party(self.id))
        self.stage = 'confirming all four party members'
        while not self.intact():
            await asyncio.sleep(0.2)
        await self._step('making party private', leader.party.set_privacy(lib.PartyPrivacy.PRIVATE))
        await self._step('setting playlist', leader.party.set_playlist(playlist))
        await self._step('setting region', leader.party.set_region(lib.Region(region)))
        await self._step('setting squad fill', leader.party.set_fill(False))
        for index, client in enumerate(self.clients):
            role = 'leader' if index == 0 else f'member {index}'
            await self._step(f'readying {role}', client.party.me.set_ready(lib.ReadyState.READY))
        return self.id

    async def start_matchmaking(self, playlist, region, build_id, playlist_version):
        """Set the party-service matchmaking meta the way a real client does on
        queue. Without this the party stays 'NotMatchmaking' and the matchmaker
        never seats the tickets."""
        if not self.clients:
            return
        leader = self.clients[0]
        meta = leader.party.meta
        info = {'PartyMatchmakingInfo': {
            'buildId': int(build_id),
            'hotfixVersion': int(playlist_version),
            'regionId': region,
            'playlistName': playlist,
            'tournamentId': '',
            'eventWindowId': '',
            'linkCode': playlist,
        }}
        updated = {
            'Default:MatchmakingState_s': meta.set_prop(
                'Default:MatchmakingState_s', 'Matchmaking'),
            'Default:MatchmakingResult_s': meta.set_prop(
                'Default:MatchmakingResult_s', 'NoResults'),
            'Default:MatchmakingInfoString_s': meta.set_prop(
                'Default:MatchmakingInfoString_s', ''),
            'Default:PartyMatchmakingInfo_j': meta.set_prop(
                'Default:PartyMatchmakingInfo_j', info),
            'Default:GameSessionKey_s': meta.set_prop(
                'Default:GameSessionKey_s', ''),
        }
        await self._step('setting matchmaking meta',
                         leader.party.patch(updated=updated))

    def matchmaking_state(self):
        """Party-service matchmaking meta that the real client sets on queue.

        The EOS ticket alone never matches for a party, so this is the field
        set a real-client capture must be compared against. Contains no
        credentials.
        """
        if not self.clients:
            return {}
        try:
            meta = self.clients[0].party.meta
        except Exception:
            return {}
        keys = ('Default:MatchmakingState_s', 'Default:MatchmakingResult_s',
                'Default:MatchmakingInfoString_s', 'Default:PartyMatchmakingInfo_j',
                'Default:GameSessionKey_s')
        state = {}
        for key in keys:
            try:
                state[key] = meta.get_prop(key)
            except Exception:
                state[key] = None
        return state

    def intact(self):
        expected = {a['accountId'] for a in self.accounts}
        return bool(self.id and len(self.clients) == 4 and
                    all(not task.done() for task in self.tasks) and
                    all(client.party and client.party.id == self.id and
                        {m.id for m in client.party.members} == expected
                        for client in self.clients) and
                    self.clients[0].party.leader.id == self.accounts[0]['accountId'])

    async def monitor(self):
        while self.intact():
            await asyncio.sleep(1)
        raise PartyError('The party changed or disconnected. Queue stopped; run /mmparty again.')

    async def close(self):
        for client in self.clients:
            client._party_shutdown = True
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        async def close_one(client):
            try:
                await asyncio.wait_for(client.close(), timeout=15)
            except Exception:
                pass
        # Keep the leader connected until followers have left.
        for client in reversed(self.clients):
            await close_one(client)
