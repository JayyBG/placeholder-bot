import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault('FORTNITE_BASIC_TOKEN', 'offline-test')
import lobby_bot
from eos_queue import join_body, PREFIX, run_eos_account
from eos_auth import EOSIdentity
from party_control import (FortniteParty, PartyError, describe_failure, make_device_auth,
                           resolve_members, use_rest_account_lookup)


ACCOUNTS = [dict(accountId=f'id{i}', accountName=f'Bot{i}', deviceId='device', secret='test')
            for i in range(4)]


class SelectionTests(unittest.TestCase):
    def test_http_error_reports_code_but_no_credentials(self):
        error = RuntimeError('Bearer private-token')
        error.status = 403
        error.message_code = 'errors.com.epicgames.account.invalid_account_credentials'
        error.request_headers = {'Authorization': 'private-token'}
        error.route = 'https://example.test/?token=private-token'
        wrapped = RuntimeError('wrapper-secret')
        wrapped.__cause__ = error
        text = describe_failure(wrapped, 'logging in member 2')
        self.assertIn('logging in member 2', text)
        self.assertIn('HTTP 403', text)
        self.assertIn(error.message_code, text)
        self.assertNotIn('private-token', text)
        self.assertNotIn('wrapper-secret', text)

    def test_error_code_rejects_unstructured_text(self):
        error = RuntimeError('secret')
        error.message_code = 'Bearer secret'
        self.assertNotIn('secret', describe_failure(error, 'setting playlist'))

    def test_mixed_names_and_ids_keep_leader_first(self):
        self.assertEqual(resolve_members(ACCOUNTS, ['bot2', 'id0', 'Bot1', 'id3']),
                         [ACCOUNTS[i] for i in (2, 0, 1, 3)])

    def test_duplicate_unknown_and_ambiguous_rejected(self):
        for values in (['id0'] * 4, ['id0', 'id1', 'id2', 'missing']):
            with self.assertRaises(PartyError):
                resolve_members(ACCOUNTS, values)
        with self.assertRaises(PartyError):
            resolve_members(ACCOUNTS + [dict(ACCOUNTS[1], accountName='Bot0')],
                            ['Bot0', 'id1', 'id2', 'id3'])

    def test_eos_uses_real_party_and_all_product_ids(self):
        run = SimpleNamespace(playlist='playlist_ranked_squads', region='EU', subregion='')
        payload = json.loads(join_body('p0', run, 'build', '1', 'GB',
            overrides={PREFIX + 'SocialPartyId': 'wrong',
                       '/Fortnite.com/BattleRoyale/Matchmaking:TeamSize': 'Duo'},
            party_id='real-party', party_members=['p0', 'p1', 'p2', 'p3']))
        self.assertEqual(payload['partyMembers'], ['p0', 'p1', 'p2', 'p3'])
        self.assertEqual(payload['attributes'][PREFIX + 'SocialPartyId'], 'real-party')
        self.assertEqual(payload['attributes']['/Fortnite.com/BattleRoyale/Matchmaking:TeamSize'], 'Squad')
        with self.assertRaises(ValueError):
            join_body('p0', run, 'build', '1', 'GB', party_id='party', party_members=['p0'] * 4)

    def test_party_preserves_working_solo_pool_attributes(self):
        run = SimpleNamespace(playlist='playlist_ranked_squads', region='ASIA', subregion='')
        for fill in (None, 'Fill', 'NoFill'):
            with self.subTest(fill=fill):
                profile = {PREFIX + 'SquadFill': fill, PREFIX + 'Ranked': 'Ranked',
                           PREFIX + 'Microphone': 'Disabled'}
                solo = json.loads(join_body('p0', run, 'build', '1', 'TOK', overrides=profile))
                party = json.loads(join_body('p0', run, 'build', '1', 'TOK', overrides=profile,
                    party_id='real-party', party_members=['p0', 'p1', 'p2', 'p3']))
                solo['attributes'].pop(PREFIX + 'SocialPartyId')
                party['attributes'].pop(PREFIX + 'SocialPartyId')
                self.assertEqual(party['attributes'], solo['attributes'])
                if fill is None:
                    self.assertNotIn(PREFIX + 'SquadFill', party['attributes'])


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        lobby_bot._ACCOUNT_CLAIMS.clear()
        lobby_bot._ACCOUNT_CLAIMS_LOCK = None
        self.bot = object.__new__(lobby_bot.LobbyBot)
        self.bot.active_runs = {}
        self.bot.allowed = lambda _: True
        self.interaction = SimpleNamespace(
            user=SimpleNamespace(id=123), namespace=SimpleNamespace(),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            edit_original_response=AsyncMock())

    async def invoke(self, **overrides):
        args = dict(leader='id0', member1='id1', member2='id2', member3='id3',
                    playlistid='playlist_ranked_squads')
        args.update(overrides)
        with patch('lobby_bot.load_accounts', return_value=ACCOUNTS), \
             patch('lobby_bot.load_party_library'), patch('lobby_bot.MAX_MM_BOTS', 100):
            await lobby_bot.LobbyBot.mmparty.callback(self.bot, self.interaction, **args)

    async def test_busy_account_does_not_partially_claim(self):
        lobby_bot._ACCOUNT_CLAIMS['id2'] = 'other-run'
        await self.invoke()
        self.assertEqual(lobby_bot._ACCOUNT_CLAIMS, {'id2': 'other-run'})
        self.assertEqual(self.bot.active_runs, {})

    async def test_reject_duplicate_and_duos(self):
        await self.invoke(member3='id0')
        await self.invoke(playlistid='playlist_ranked_duos')
        self.assertEqual(lobby_bot._ACCOUNT_CLAIMS, {})
        self.assertEqual(self.bot.active_runs, {})

    async def test_reserve_all_and_stop_before_start(self):
        self.bot.run_party = AsyncMock()
        await self.invoke()
        run = next(iter(self.bot.active_runs[123].values()))
        self.assertEqual(run.party_accounts, ACCOUNTS)
        self.assertEqual(set(lobby_bot._ACCOUNT_CLAIMS), {'id0', 'id1', 'id2', 'id3'})
        await self.bot.stop_run(run, save_history=False)
        self.assertEqual(lobby_bot._ACCOUNT_CLAIMS, {})

    async def test_unauthorized_autocomplete_hides_accounts(self):
        self.bot.allowed = lambda _: False
        self.assertEqual(await self.bot.party_account_choices(self.interaction, ''), [])

    async def test_autocomplete_excludes_busy_and_selected(self):
        self.interaction.namespace.leader = 'id0'
        lobby_bot._ACCOUNT_CLAIMS['id1'] = 'other'
        with patch('lobby_bot.load_accounts', return_value=ACCOUNTS):
            choices = await self.bot.party_account_choices(self.interaction, 'bot')
        self.assertEqual([c.value for c in choices], ['id2', 'id3'])

    async def test_setup_failure_cleans_up_without_queue_or_secret_error(self):
        run = lobby_bot.MMRun('test', 4, 'playlist_ranked_squads', 'EU', '', party_accounts=ACCOUNTS)
        party = SimpleNamespace(open=AsyncMock(side_effect=RuntimeError('secret-credential')),
                                close=AsyncMock())
        self.bot.run_account = AsyncMock()
        with patch('lobby_bot.FortniteParty', return_value=party), \
             patch('lobby_bot.PARTY_OPEN_ATTEMPTS', 1):
            await self.bot.run_party(self.interaction, run)
        self.bot.run_account.assert_not_awaited()
        party.close.assert_awaited_once()
        self.assertNotIn('secret-credential', str(run.errors))
        self.assertEqual(run.party_state, 'failed')
        self.assertEqual(run.failed, {'id0', 'id1', 'id2', 'id3'})

    async def test_legacy_party_runs_one_worker_per_member(self):
        run = lobby_bot.MMRun('test', 4, 'playlist_ranked_squads', 'EU', '',
                              party_accounts=ACCOUNTS)
        party = SimpleNamespace(open=AsyncMock(return_value='real-party'),
                                close=AsyncMock(),
                                matchmaking_state=lambda: {},
                                monitor=AsyncMock(side_effect=PartyError('Disconnected')))
        started = []

        async def fake_run_account(interaction, run, account):
            started.append(account['accountId'])
            await asyncio.Event().wait()

        self.bot.run_account = fake_run_account
        with patch('lobby_bot.FortniteParty', return_value=party), \
             patch('lobby_bot.MM_PARTY_TRANSPORT', 'legacy'):
            await self.bot.run_party(self.interaction, run)
        self.assertEqual(set(started), {'id0', 'id1', 'id2', 'id3'})
        self.assertEqual(run.transport, 'legacy')

    async def test_eos_party_uses_single_coordinator_worker(self):
        run = lobby_bot.MMRun('test', 4, 'playlist_ranked_squads', 'EU', '',
                              party_accounts=ACCOUNTS)
        party = SimpleNamespace(open=AsyncMock(return_value='real-party'),
                                close=AsyncMock(),
                                matchmaking_state=lambda: {},
                                monitor=AsyncMock(side_effect=PartyError('Disconnected')))
        started = []

        async def fake_run_account(interaction, run, account):
            started.append(account['accountId'])
            await asyncio.Event().wait()

        self.bot.run_account = fake_run_account
        with patch('lobby_bot.FortniteParty', return_value=party), \
             patch('lobby_bot.MM_PARTY_TRANSPORT', 'eos'):
            await self.bot.run_party(self.interaction, run)
        self.assertEqual(started, ['id0'])
        self.assertEqual(run.transport, 'eos')

    async def test_disconnect_cancels_group_queue_and_releases_everyone(self):
        run = lobby_bot.MMRun('test', 4, 'playlist_ranked_squads', 'EU', '', party_accounts=ACCOUNTS)
        for a in ACCOUNTS:
            lobby_bot._ACCOUNT_CLAIMS[a['accountId']] = run.run_id
        party = SimpleNamespace(open=AsyncMock(return_value='real-party'), close=AsyncMock(),
                                monitor=AsyncMock(side_effect=PartyError('Disconnected')))
        cancelled = asyncio.Event()
        async def queue(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.bot.run_account = queue
        with patch('lobby_bot.FortniteParty', return_value=party):
            await self.bot.run_party(self.interaction, run)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(lobby_bot._ACCOUNT_CLAIMS, {})
        party.close.assert_awaited_once()


class PartyClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_party_assembly_verifies_before_ready(self):
        clients = []
        async def start():
            await asyncio.Event().wait()
        def factory(**kwargs):
            account = ACCOUNTS[len(clients)]
            member = SimpleNamespace(id=account['accountId'])
            client = SimpleNamespace(start=start, wait_until_ready=AsyncMock(),
                                     close=AsyncMock(), add_event_handler=lambda *args: None,
                                     http=SimpleNamespace(account_get_by_user_id=AsyncMock(),
                                                          account_get_external_auths_by_id=AsyncMock()))
            client.party = SimpleNamespace(
                id='party-' + member.id, members=[member], leader=member,
                set_privacy=AsyncMock(), set_playlist=AsyncMock(), set_region=AsyncMock(),
                set_fill=AsyncMock(), me=SimpleNamespace(set_ready=AsyncMock()))
            async def join(party_id):
                roster = clients[0].party.members + [member]
                for joined in clients:
                    if joined is client or joined.party.id == party_id:
                        joined.party.id = party_id
                        joined.party.members = roster[:]
                        joined.party.leader = clients[0].party.leader
            client.join_party = join
            clients.append(client)
            return client
        class FakeDeviceAuth:
            def __init__(self, **kwargs):
                self.options = kwargs
        library = SimpleNamespace(
            Client=factory, ClientParty=object, DeviceAuth=FakeDeviceAuth,
            DefaultPartyConfig=lambda **kwargs: kwargs, Region=lambda x: x,
            PartyPrivacy=SimpleNamespace(PRIVATE='private', PUBLIC='public'),
            ReadyState=SimpleNamespace(READY='ready'))
        party = FortniteParty(ACCOUNTS, library=library)
        try:
            self.assertEqual(await asyncio.wait_for(party.open('playlist_ranked_squads', 'EU'), 1),
                             'party-id0')
            self.assertTrue(party.intact())
            for client in clients:
                client.party.me.set_ready.assert_awaited_once_with('ready')
            self.assertEqual(clients[0].party.set_privacy.await_args.args, ('private',))
        finally:
            await party.close()
        self.assertTrue(all(t.done() for t in party.tasks))

    async def test_start_failure_does_not_wait_forever_for_ready(self):
        party = FortniteParty(ACCOUNTS, library=SimpleNamespace())
        client = SimpleNamespace(start=AsyncMock(side_effect=RuntimeError('login failed')),
                                 wait_until_ready=AsyncMock(side_effect=lambda: None))
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(party._start_client(client), timeout=1)

    async def test_matchmaking_state_reports_meta_without_credentials(self):
        class Meta:
            def get_prop(self, key):
                return {'Default:MatchmakingState_s': 'NotMatchmaking'}.get(key)
        party = FortniteParty(ACCOUNTS, library=SimpleNamespace())
        party.clients = [SimpleNamespace(party=SimpleNamespace(meta=Meta()))]
        state = party.matchmaking_state()
        self.assertEqual(state['Default:MatchmakingState_s'], 'NotMatchmaking')
        self.assertIn('Default:PartyMatchmakingInfo_j', state)
        party.clients = [SimpleNamespace(party=SimpleNamespace())]
        self.assertEqual(party.matchmaking_state(), {})

    async def test_membership_and_leader_are_required(self):
        party = FortniteParty(ACCOUNTS, library=SimpleNamespace())
        party.id = 'real-party'
        members = [SimpleNamespace(id=a['accountId']) for a in ACCOUNTS]
        party.clients = [SimpleNamespace(party=SimpleNamespace(
            id='real-party', members=members[:], leader=members[0])) for _ in ACCOUNTS]
        self.assertTrue(party.intact())
        party.clients[2].party.members.pop()
        self.assertFalse(party.intact())


class GroupQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_lookup_uses_rest_and_preserves_records(self):
        records = [{'type': 'xbl', 'accountId': 'id0', 'authIds': [{'id': 'external'}],
                    'externalDisplayName': 'Player'}]
        old_graphql = AsyncMock(side_effect=AssertionError('GraphQL must not be called'))
        client = SimpleNamespace(auth=SimpleNamespace(account_id='id0'), http=SimpleNamespace(
            account_graphql_get_clients_external_auths=old_graphql,
            account_get_by_user_id=AsyncMock(),
            account_get_external_auths_by_id=AsyncMock(return_value=records)))
        rest = client.http.account_get_external_auths_by_id
        use_rest_account_lookup(client)
        result = await client.http.account_graphql_get_clients_external_auths(priority=2)
        expected = [{**records[0], 'authIds': [{'id': 'external', 'type': 'xbl'}]}]
        self.assertEqual(result, {'myAccount': {'externalAuths': expected}})
        self.assertEqual(records[0]['authIds'], [{'id': 'external'}])
        rest.assert_awaited_once_with('id0', priority=2)
        old_graphql.assert_not_awaited()

    async def test_rest_lookup_does_not_hide_errors(self):
        client = SimpleNamespace(auth=SimpleNamespace(account_id='id0'), http=SimpleNamespace(
            account_get_by_user_id=AsyncMock(),
            account_get_external_auths_by_id=AsyncMock(side_effect=RuntimeError('REST failure'))))
        rest = client.http.account_get_external_auths_by_id
        use_rest_account_lookup(client)
        with self.assertRaisesRegex(RuntimeError, 'REST failure'):
            await client.http.account_graphql_get_clients_external_auths()
        rest.side_effect = None
        rest.return_value = {'error': 'bad response'}
        with self.assertRaises(PartyError):
            await client.http.account_graphql_get_clients_external_auths()
        rest.return_value = []
        self.assertEqual(await client.http.account_graphql_get_clients_external_auths(),
                         {'myAccount': {'externalAuths': []}})

    async def test_sparse_profiles_and_external_auth_shapes_with_real_library(self):
        try:
            import fortnitepy
        except ImportError:
            self.skipTest('Optional party library not installed')
        for record in (
            {'type': 'xbl', 'externalAuthId': 'external'},
            {'type': 'xbl', 'authIds': []},
            {'type': 'xbl', 'authIds': [{'id': 'external'}]},
        ):
            with self.subTest(record=record):
                client = fortnitepy.Client(auth=fortnitepy.DeviceAuth(
                    device_id='offline', account_id='id0', secret='offline'))
                client.auth._authenticate = AsyncMock()
                client.http.account_get_by_user_id = AsyncMock(return_value={'id': 'id0'})
                # Separate response objects, just as independent HTTP requests return.
                import copy
                client.http.account_get_external_auths_by_id = AsyncMock(
                    side_effect=lambda *a, **kw: copy.deepcopy([record]))
                client.http.graphql_request = AsyncMock(side_effect=AssertionError('GraphQL called'))
                client.refresh_caches = AsyncMock()
                client.xmpp.run = AsyncMock()
                client.initialize_party = AsyncMock()
                use_rest_account_lookup(client)
                try:
                    await client._login()
                    self.assertEqual(client.user.id, 'id0')
                    self.assertIsNone(client.user.name)
                    self.assertIsNone(client.user.minor_verified)
                    client.initialize_party.assert_awaited_once()
                    client.http.graphql_request.assert_not_awaited()
                finally:
                    await client.http.close()

    async def test_profile_adapter_preserves_values_and_rejects_identity_mismatch(self):
        profile = {'id': 'id0', 'name': 'Existing name', 'emailVerified': False}
        rest = AsyncMock(return_value=profile)
        client = SimpleNamespace(auth=SimpleNamespace(account_id='id0'), http=SimpleNamespace(
            account_get_by_user_id=rest, account_get_external_auths_by_id=AsyncMock(return_value=[])))
        use_rest_account_lookup(client)
        result = await client.http.account_get_by_user_id('id0', priority=1)
        self.assertEqual(result['name'], 'Existing name')
        self.assertIs(result['emailVerified'], False)
        self.assertNotIn('country', profile)
        rest.return_value = {'id': 'other'}
        with self.assertRaises(PartyError):
            await client.http.account_get_by_user_id('id0')

    async def test_device_auth_uses_configured_client_and_surfaces_corrections(self):
        class FakeAuth:
            def __init__(self, **kwargs):
                self.__dict__.update(kwargs)
        with patch.dict(os.environ, {'FORTNITE_BASIC_TOKEN': 'configured-basic'}):
            auth = make_device_auth(SimpleNamespace(DeviceAuth=FakeAuth), ACCOUNTS[0])
        grant = AsyncMock(side_effect=RuntimeError('correction required'))
        auth.client = SimpleNamespace(http=SimpleNamespace(account_oauth_grant=grant))
        with self.assertRaises(RuntimeError):
            await auth.ios_authenticate()
        self.assertEqual(grant.await_args.kwargs['auth'], 'basic configured-basic')
        self.assertEqual(grant.await_count, 1)

    async def _queue_party(self, mode):
        run = lobby_bot.MMRun('group', 4, 'playlist_ranked_squads', 'EU', '',
                              party_accounts=ACCOUNTS, party_id='real-party')
        run.party = SimpleNamespace(intact=lambda: True)
        cog = SimpleNamespace(http=None, update_status=AsyncMock())
        identities = [EOSIdentity('token', f'p{i}', 300, 'fortnite', 'epic') for i in range(4)]
        bodies = []
        async def request(cog, method, url, **kwargs):
            if '/join?' in url:
                bodies.append(json.loads(kwargs['data']))
                return {'ticketId': url.split('ticketId=')[1]}
            if '/heartbeat' in url:
                return {'ticketState': 'MATCH_ASSIGNED', 'terminalStateDetail': {'payload': 'jwt'}}
            return {}
        with patch('eos_queue.authenticate_account', AsyncMock(side_effect=identities)) as auth, \
             patch('eos_queue._request', side_effect=request), \
             patch('eos_queue._decode_jwt_payload', return_value={'session': {'id': 'session'}}), \
             patch('eos_queue._join_game_session', new_callable=AsyncMock) as join, \
             patch('eos_queue.PARTY_TICKET_MODE', mode), \
             patch('eos_queue.load_profile', return_value={}):
            result = await run_eos_account(cog, None, run, ACCOUNTS[0], basic_token='test',
                deployment_id='test', proxy=None, build_id='build', version='1', subregions='GB')
        return result, auth, bodies, join, run

    async def test_every_party_member_owns_a_ticket_sharing_the_roster(self):
        result, auth, bodies, join, run = await self._queue_party('all')
        self.assertTrue(result)
        self.assertEqual(auth.await_count, 4)
        self.assertEqual(len(bodies), 4)
        self.assertEqual([b['playerId'] for b in bodies], ['p0', 'p1', 'p2', 'p3'])
        for body in bodies:
            self.assertEqual(body['partyMembers'], ['p0', 'p1', 'p2', 'p3'])
            self.assertEqual(body['attributes'][PREFIX + 'SocialPartyId'], 'real-party')
        self.assertEqual([c.kwargs['epic_account_id'] for c in join.await_args_list],
                         ['id0', 'id1', 'id2', 'id3'])
        self.assertTrue(all(c.kwargs['session_id'] == 'session' for c in join.await_args_list))

    async def test_leader_mode_matches_all_members_to_one_ticket(self):
        result, auth, bodies, join, run = await self._queue_party('leader')
        self.assertTrue(result)
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]['playerId'], 'p0')
        self.assertEqual(bodies[0]['partyMembers'], ['p0', 'p1', 'p2', 'p3'])
        self.assertEqual([c.kwargs['epic_account_id'] for c in join.await_args_list],
                         ['id0', 'id1', 'id2', 'id3'])

    async def test_solo_account_still_emits_exactly_one_ticket(self):
        run = lobby_bot.MMRun('solo', 1, 'playlist_ranked_squads', 'EU', '')
        cog = SimpleNamespace(http=None, update_status=AsyncMock())
        identity = EOSIdentity('token', 'p0', 300, 'fortnite', 'epic')
        bodies = []
        async def request(cog, method, url, **kwargs):
            if '/join?' in url:
                bodies.append(json.loads(kwargs['data']))
                return {'ticketId': url.split('ticketId=')[1]}
            if '/heartbeat' in url:
                return {'ticketState': 'MATCH_ASSIGNED', 'terminalStateDetail': {'payload': 'jwt'}}
            return {}
        with patch('eos_queue.authenticate_account', AsyncMock(return_value=identity)), \
             patch('eos_queue._request', side_effect=request), \
             patch('eos_queue._decode_jwt_payload', return_value={'session': {'id': 'session'}}), \
             patch('eos_queue._join_game_session', new_callable=AsyncMock) as join, \
             patch('eos_queue.PARTY_TICKET_MODE', 'all'), \
             patch('eos_queue.load_profile', return_value={}):
            result = await run_eos_account(cog, None, run, {'accountId': 'id0'},
                basic_token='test', deployment_id='test', proxy=None,
                build_id='build', version='1', subregions='GB')
        self.assertTrue(result)
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]['playerId'], 'p0')
        self.assertEqual(bodies[0]['partyMembers'], ['p0'])
        join.assert_awaited_once()
        self.assertEqual(join.await_args.kwargs['epic_account_id'], 'id0')


if __name__ == '__main__':
    unittest.main()
