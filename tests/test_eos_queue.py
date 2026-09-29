import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from eos_auth import EOSIdentity, authenticate_account  # noqa: F401
from eos_queue import (
    CAPTURED_PLAYLIST,
    CLOSE_METHOD,
    EOSHTTPError,
    HEARTBEAT_METHOD,
    PLATFORM_GROUP,
    _redact_sensitive,
    infer_build_mode,
    infer_ranked,
    infer_team_size,
    join_body,
    run_eos_account,
)


def _resp(status, body=None, headers=None, read_value=b""):
    resp = SimpleNamespace(
        status=status,
        headers=headers or {},
        json=AsyncMock(return_value=body) if body is not None
             else AsyncMock(side_effect=Exception("no json")),
        read=AsyncMock(return_value=read_value),
    )
    return resp


def _ctx(resp):
    manager = AsyncMock()
    manager.__aenter__.return_value = resp
    manager.__aexit__.return_value = None
    return manager


class QueueHarness:
    def __init__(self, script):
        self.calls = []
        self._script = list(script)

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self._script:
            raise AssertionError(f"unexpected call: {method} {url}")
        responder = self._script.pop(0)
        return responder(method, url, kwargs)


def make_run():
    return SimpleNamespace(
        playlist=CAPTURED_PLAYLIST, region="ASIA", subregion="",
        stop_event=asyncio.Event(), connected=set(), queued=set(),
        matched=set(), failed=set(), errors={},
        last_embed_at=0.0, assignments=0, requeues=0,
    )


def make_cog(harness):
    return SimpleNamespace(
        http=SimpleNamespace(request=Mock(side_effect=harness.request)),
        update_status=AsyncMock(),
    )


class JoinBodyTests(unittest.TestCase):
    def test_body_carries_the_configured_platform_group(self):
        run = make_run()
        body = join_body("player", run, "57379872", "1", "TOK,MUM")
        parsed = json.loads(body)
        self.assertEqual(
            parsed["attributes"]["/Fortnite.com/Matchmaking:PlatformGroup"],
            PLATFORM_GROUP,
        )

    def test_team_size_follows_the_playlist(self):
        self.assertEqual(infer_team_size("playlist_sunflowernobuildsquad"), "Squad")
        self.assertEqual(infer_team_size("playlist_habanero_nobuild_sunflower_duos"), "Duo")
        self.assertEqual(infer_team_size("playlist_nobuildsolo"), "Solo")

    def test_ranked_follows_the_playlist(self):
        self.assertEqual(infer_ranked("playlist_ranked_buildsolo"), "Ranked")
        self.assertEqual(infer_ranked("playlist_sunflowernobuildsquad"), "Unranked")

    def test_build_mode_follows_the_playlist(self):
        self.assertEqual(
            infer_build_mode("playlist_habanero_nobuild_sunflower_duos"), "Zero")
        self.assertEqual(
            infer_build_mode("playlist_habanero_sunflower_squads"), "Build")

    def test_squad_ticket_mirrors_pool_attributes(self):
        run = make_run()
        run.playlist = "playlist_sunflowernobuildsquad"
        attrs = json.loads(join_body("player", run, "57379872", "1", "TOK,MUM"))["attributes"]
        self.assertEqual(attrs["/Fortnite.com/BattleRoyale/Matchmaking:TeamSize"], "Squad")
        self.assertEqual(attrs["/Fortnite.com/Matchmaking:Ranked"],
                         infer_ranked(run.playlist))
        self.assertEqual(attrs["/Fortnite.com/Matchmaking:SquadFill"], "NoFill")

    def test_profile_overrides_win_and_dynamic_keys_are_protected(self):
        run = make_run()
        attrs = json.loads(join_body(
            "player", run, "57379872", "1", "TOK,MUM",
            overrides={"/Fortnite.com/Matchmaking:Ranked": "Ranked",
                       "/Fortnite.com/Matchmaking:SquadFill": None,
                       "/Fortnite.com/Matchmaking:Region": "NOPE"}))["attributes"]
        self.assertEqual(attrs["/Fortnite.com/Matchmaking:Ranked"], "Ranked")
        self.assertNotIn("/Fortnite.com/Matchmaking:SquadFill", attrs)
        self.assertEqual(attrs["/Fortnite.com/Matchmaking:Region"], "ASIA")


class DiagnosticTests(unittest.TestCase):
    def test_summary_includes_structured_fields(self):
        err = EOSHTTPError(method="POST", url="https://x/y?ticketId=secret",
                           status=404, error_code="ticket_not_found",
                           error_message="no ticket", correlation_id="abc")
        s = err.summary()
        self.assertIn("POST https://x/y HTTP 404", s)
        self.assertIn("code=ticket_not_found", s)
        self.assertIn("msg=no ticket", s)
        self.assertIn("corr=abc", s)
        self.assertNotIn("secret", s)

    def test_summary_omits_missing_fields_cleanly(self):
        err = EOSHTTPError(method="GET", url="https://x/y", status=500,
                           error_code=None, error_message=None,
                           correlation_id=None)
        self.assertEqual(err.summary(), "GET https://x/y HTTP 500")

    def test_summary_keeps_full_server_message_and_body(self):
        reason = ("Ticket 032866a5ff39f570c8519f614fdcf7f5 has an invalid "
                  "state for the requested operation and was removed from "
                  "the matchmaking queue by the reconciliation service.")
        body = {"errorCode": "matchmaking_service_error.ticket_heartbeat_failure.200007",
                "errorMessage": reason,
                "correlationId": "corr-1",
                "extraDetail": "party-membership-unverified"}
        err = EOSHTTPError(method="PUT", url="https://x/y", status=404,
                           error_code=body["errorCode"],
                           error_message=reason, correlation_id="corr-1",
                           body=body)
        text = err.summary()
        self.assertIn(reason, text)            # not truncated at 120 chars
        self.assertIn("extraDetail", text)     # whole body is surfaced
        self.assertIn("party-membership-unverified", text)

    def test_redact_sensitive_hides_assignment_credentials(self):
        body = {"ticketState": "MATCHMAKING",
                "terminalStateDetail": {"payload": "aa.bb.cc"},
                "access_token": "secret", "queueTime": 12}
        out = _redact_sensitive(body)
        self.assertEqual(out["ticketState"], "MATCHMAKING")
        self.assertEqual(out["queueTime"], 12)
        self.assertEqual(out["terminalStateDetail"]["payload"], "<redacted>")
        self.assertEqual(out["access_token"], "<redacted>")


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, run, script, *, expires_in=3599):
        harness = QueueHarness(script)
        cog = make_cog(harness)
        with patch("eos_queue.authenticate_account",
                   AsyncMock(return_value=EOSIdentity("token", "player",
                                                       expires_in,
                                                       "ft-token"))):
            result = await run_eos_account(
                cog, None, run, {"accountId": "accountid000000000000"},
                basic_token="basic", deployment_id="deployment",
                proxy="http://proxy:8888",
                build_id="57379872", version="1", subregions="TOK",
            )
        return harness, result

    async def test_heartbeat_uses_put_method(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def hb_resp(method, url, kwargs):
            run.stop_event.set()
            return _ctx(_resp(200, {"ticketState": "MATCHMAKING",
                                     "terminalStateDetail": None}))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(200, {}))

        harness, _ = await self._run(run, [join_resp, hb_resp, close_resp])
        methods = [c[0] for c in harness.calls]
        self.assertEqual(methods[0], "POST")
        self.assertEqual(methods[1], HEARTBEAT_METHOD)
        self.assertEqual(methods[1], "PUT")
        self.assertEqual(methods[2], CLOSE_METHOD)

    async def test_correlation_id_header_is_attached_to_every_request(self):
        run = make_run()

        def responder(method, url, kwargs):
            hdrs = kwargs.get("headers") or {}
            assert hdrs.get("X-Epic-Correlation-ID", "").startswith("EOS-"), hdrs
            if "/join?" in url:
                return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))
            if url.endswith("/heartbeat"):
                run.stop_event.set()
                return _ctx(_resp(200, {"ticketState": "MATCHMAKING"}))
            return _ctx(_resp(200, {}))

        await self._run(run, [responder, responder, responder])

    async def test_embed_refreshes_during_heartbeat_loop(self):
        run = make_run()
        hb_count = {"n": 0}

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def hb_resp(method, url, kwargs):
            hb_count["n"] += 1
            if hb_count["n"] >= 3:
                run.stop_event.set()
            return _ctx(_resp(200, {"ticketState": "MATCHMAKING"}))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(200, {}))

        harness = QueueHarness([join_resp, hb_resp, hb_resp, hb_resp, close_resp])
        cog = make_cog(harness)

        with patch("eos_queue.authenticate_account",
                   AsyncMock(return_value=EOSIdentity("token", "player", 3599,
                                                      "ft-token"))), \
             patch("eos_queue.HEARTBEAT_INTERVAL", 0.01), \
             patch("eos_queue.EMBED_REFRESH_INTERVAL", 0.0), \
             patch("eos_queue.LIVENESS_LOG_INTERVAL", 999.0):
            await run_eos_account(
                cog, None, run, {"accountId": "accountid000000000000"},
                basic_token="basic", deployment_id="deployment",
                proxy="http://proxy:8888",
                build_id="57379872", version="1", subregions="TOK",
            )

        self.assertGreaterEqual(cog.update_status.await_count, 5)

    async def test_match_assigned_populates_assignments_and_returns_true(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def hb_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketState": "MATCH_ASSIGNED",
                                     "terminalStateDetail": {
                                         "payload": "aa.bb.cc"}}))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(404, body=None))

        _, matched = await self._run(run, [join_resp, hb_resp, close_resp])
        self.assertTrue(matched)
        self.assertIn("accountid000000000000", run.matched)
        self.assertEqual(run.assignments, 1)

    async def test_heartbeat_404_surfaces_error_code_and_still_closes(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def hb_resp(method, url, kwargs):
            return _ctx(_resp(
                404,
                {"errorCode": "ticket_not_found",
                 "errorMessage": "no ticket",
                 "correlationId": "corr-body-1"},
                headers={"X-Epic-Correlation-Id": "corr-hdr-2"},
            ))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(404, {"errorCode": "ticket_not_found"}))

        harness, matched = await self._run(run, [join_resp, hb_resp, close_resp])
        self.assertFalse(matched)
        err = run.errors["accountid000000000000"]
        self.assertIn("HTTP 404", err)
        self.assertIn("code=ticket_not_found", err)
        self.assertTrue(run.eos_retryable)

    async def test_unknown_heartbeat_state_does_not_churn_or_mark_failed(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def hb_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketState": "MYSTERY_STATE",
                                     "terminalStateDetail": None}))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(200, {}))

        harness, matched = await self._run(run, [join_resp, hb_resp, close_resp])
        self.assertEqual(len(harness.calls), 3)
        self.assertFalse(matched)
        self.assertFalse(run.failed)

    async def test_close_failure_after_successful_stop_does_not_mark_failed(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def hb_resp(method, url, kwargs):
            run.stop_event.set()
            return _ctx(_resp(200, {"ticketState": "MATCHMAKING"}))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(500, {"errorCode": "server_oops"}))

        await self._run(run, [join_resp, hb_resp, close_resp])
        self.assertFalse(run.failed)

    async def test_close_404_is_treated_as_expected_release(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def hb_resp(method, url, kwargs):
            run.stop_event.set()
            return _ctx(_resp(200, {"ticketState": "MATCHMAKING"}))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(404, body=None,
                              headers={"x-epic-correlation-id": "corr-x"}))

        await self._run(run, [join_resp, hb_resp, close_resp])
        self.assertFalse(run.failed)

    async def test_join_failure_does_not_attempt_close(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(404, {"errorCode": "bad_request"}))

        harness, matched = await self._run(run, [join_resp])
        self.assertFalse(matched)
        self.assertEqual([c[0] for c in harness.calls], ["POST"])
        self.assertIn("accountid000000000000", run.errors)

    async def test_token_expiry_stops_without_churning(self):
        run = make_run()

        def join_resp(method, url, kwargs):
            return _ctx(_resp(200, {"ticketId": url.split("ticketId=")[1]}))

        def close_resp(method, url, kwargs):
            return _ctx(_resp(200, {}))

        harness, matched = await self._run(run, [join_resp, close_resp],
                                           expires_in=1)
        self.assertFalse(matched)
        self.assertEqual([c[0] for c in harness.calls], ["POST", CLOSE_METHOD])
        self.assertIn("accountid000000000000", run.errors)
