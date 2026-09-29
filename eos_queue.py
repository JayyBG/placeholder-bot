"""Captured EOS join transport.

Verified against client captures:
  * POST /epic/matchmaking/v2/{deployment}/ticket/join?ticketId={ticket}
  * heartbeat PUT .../ticket/{ticket}/heartbeat (MATCHMAKING / MATCH_ASSIGNED)
  * close POST .../ticket/{ticket}/close (always 404 — expected)
  * post-match session join (Fortnite game service):
      GET  /fortnite/api/matchmaking/session/{sid}
      GET  /fortnite/api/game/v2/matchmaking/account/{eid}/session/{sid}
      GET  /fortnite/api/gamesession/v2/account/{eid}/token/{sid}?sessionKey=...
      POST /fortnite/api/matchmaking/session/{sid}/join?accountId={eid}&sessionKey=...

PlatformGroup is sent directly (default "XBX", tunable via MM_PLATFORM_GROUP).
The proxy is optional — set FIDDLER_PROXY only to inspect traffic.

Not verified from captures:
  * heartbeat polling interval
  * ticket ID generation
  * which header the gamesession step requires (JWT source unconfirmed)
  * attribute values for playlists other than Reload Zero Build Duos
  * party ticket cardinality: every member owns a ticket by default
    (MM_PARTY_TICKET_MODE=all); MM_PARTY_TICKET_MODE=leader restores the
    untested single-ticket assumption. A real four-client party capture is the
    only way to confirm which the EOS v2 endpoint expects.
"""
import asyncio
import base64
import json
import os
import secrets
import time
from typing import Optional

from eos_auth import authenticate_account

PREFIX = "/Fortnite.com/Matchmaking:"
CAPTURED_PLAYLIST = "playlist_habanero_nobuild_sunflower_duos"

# Matchmaking attributes mirrored from the real client capture. These are
# pool separators: if they differ from the main's ticket, the matchmaker will
# never seat the two together. Override per environment as needed.
PLATFORM_GROUP = os.getenv("MM_PLATFORM_GROUP", "All").strip() or "All"
PLATFORM = os.getenv("MM_PLATFORM", "IOS").strip() or "IOS"
INPUT_TYPE = os.getenv("MM_INPUT_TYPE", "TCH").strip() or "TCH"
MICROPHONE = os.getenv("MM_MICROPHONE", "Disabled").strip() or "Disabled"
# Empty = infer from the playlist ("nobuild" in the link code => Zero).
BUILD_MODE = os.getenv("MM_BUILD_MODE", "").strip()
# Empty = infer from the playlist ("ranked" in the link code => Ranked).
RANKED = os.getenv("MM_RANKED", "").strip()
SQUAD_FILL = os.getenv("MM_SQUAD_FILL", "NoFill").strip()
# Empty = infer from the playlist name (squad/duo/solo).
TEAM_SIZE = os.getenv("MM_TEAM_SIZE", "").strip()
# How many tickets a party submits. "all" = every authenticated member owns a
# ticket (each ticket carries the full roster and the shared SocialPartyId),
# matching the per-player legacy ticket model. "leader" = the previous
# single-ticket assumption (leader only). Kept switchable because the live
# server has not yet confirmed which the EOS v2 endpoint expects.
PARTY_TICKET_MODE = os.getenv("MM_PARTY_TICKET_MODE", "all").strip().lower() or "all"

# Optional JSON profile that mirrors the main client's captured attributes.
# Highest precedence: values here override the env defaults. Dynamic keys
# (BuildId/LinkCode/Region/SocialPartyId/SubRegion/PlaylistVersion) are
# ignored so they stay per-ticket. A null value removes the attribute.
PROFILE_FILE = os.getenv("MM_PROFILE_FILE", "main_profile.json").strip()

DYNAMIC_KEYS = {
    PREFIX + "BuildId",
    PREFIX + "LinkCode",
    PREFIX + "Region",
    PREFIX + "SocialPartyId",
    PREFIX + "SubRegion",
    PREFIX + "PlaylistVersion",
}


_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_profile(path=None):
    path = path or PROFILE_FILE
    if path and not os.path.isabs(path):
        path = os.path.join(_BASE_DIR, path)
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception as exc:
        # Never silently drop the profile: that would put this ticket in a
        # different pool (e.g. Ranked vs Unranked) than the rest.
        print(f"[EOS PROFILE WARN] could not read {path}: {type(exc).__name__}")
        return {}
    if not isinstance(data, dict):
        print(f"[EOS PROFILE WARN] {path} is not a JSON object")
        return {}
    attrs = data.get("attributes", data)
    return attrs if isinstance(attrs, dict) else {}

# Token for the post-match gamesession steps (3-4): eos (default) | id_token |
# fortnite | session_key. Steps 1-2 always use the opaque Epic account token.
GAME_AUTH = os.getenv("MM_GAME_AUTH", "eos").strip().lower() or "eos"

HEARTBEAT_METHOD = "PUT"
# The client releases its ticket with DELETE (observed 200). POST 404s.
CLOSE_METHOD = os.getenv("MM_CLOSE_METHOD", "DELETE").strip() or "DELETE"

# Not captured; tunable so a shorter lease can be A/B tested without a code
# change. Default stays at the observed 10s.
HEARTBEAT_INTERVAL = max(1.0, float(os.getenv("MM_HEARTBEAT_INTERVAL", "10")))
# EOS v2 tickets are hard-reaped at ~120s and heartbeats cannot extend them, so
# a ticket is replaced this many seconds after joining (well before the reap)
# to keep the party continuously queued without an expiry gap or error.
TICKET_RENEW_AT = max(30.0, float(os.getenv("MM_TICKET_RENEW_AT", "100")))
# When the pool is churning, a match by any party requeues the whole pool this
# many seconds later (all runs drop and re-join together).
REQUEUE_GATE_DELAY = max(1.0, float(os.getenv("MM_REQUEUE_DELAY", "10")))


def _arm_requeue_gate(gate, delay):
    """Arm a fresh requeue generation; the event fires `delay` seconds later.
    If a generation is already pending, keep it so several simultaneous matches
    share one coordinated requeue."""
    if gate is None:
        return
    if gate['event'] is None or gate['event'].is_set():
        gate['gen'] += 1
        gate['event'] = asyncio.Event()
        asyncio.get_running_loop().call_later(delay, gate['event'].set)


def _arm_refresh_gate(gate):
    """Arm an immediate refresh generation so every party rotates its ticket
    together (keeps the pool's queue-time aligned)."""
    if gate is None:
        return
    if gate['event'] is None or gate['event'].is_set():
        gate['gen'] += 1
        gate['event'] = asyncio.Event()
        asyncio.get_running_loop().call_soon(gate['event'].set)
# Per-request timeout for EOS/game calls. Default was 10s, which is tight when
# traffic is routed through Fiddler; a slow join killed the ticket.
REQUEST_TIMEOUT = max(5.0, float(os.getenv("MM_REQUEST_TIMEOUT", "25")))
# Back off and retry when the matchmaking service rate-limits (HTTP 429).
RATE_LIMIT_RETRIES = max(0, int(os.getenv("MM_RATE_LIMIT_RETRIES", "6")))
RATE_LIMIT_MAX_BACKOFF = max(1.0, float(os.getenv("MM_RATE_LIMIT_MAX_BACKOFF", "15")))
EMBED_REFRESH_INTERVAL = 5.0
LIVENESS_LOG_INTERVAL = 60.0

_CLOSE_READ_EMPTY = True

FORTNITE_GAME_BASE = "https://mcp-gc.live.fngw.ol.epicgames.com"
_DEFAULT_GAME_UA = ("Fortnite/++Fortnite+Release-42.20-CL-57985559 "
                    "Windows/10.0.19041.1.768.64bit")
# Shares the FORTNITE_USER_AGENT knob with lobby_bot so the client string
# stays aligned with FORTNITE_BUILD_ID across matchmaking and game calls.
FORTNITE_GAME_UA = os.getenv("FORTNITE_USER_AGENT", _DEFAULT_GAME_UA).strip() or _DEFAULT_GAME_UA
# UA presented on the EOS matchmaking join/heartbeat calls. The real client
# sends the EOS SDK string; aiohttp would otherwise send "Python/aiohttp".
EOS_MATCHMAKING_UA = os.getenv(
    "MM_EOS_UA",
    "EOS-SDK/1.19.4220.0-57893856@Fortnite (IOS/26.6) "
    "Fortnite/++Fortnite+Release-42.20-CL-57985559",
).strip()


class EOSHTTPError(RuntimeError):
    def __init__(self, *, method, url, status, error_code, error_message,
                 correlation_id, body=None):
        short_url = url.split("?", 1)[0]
        super().__init__(f"EOS {method} {short_url} -> HTTP {status}")
        self.method = method
        self.url = short_url
        self.status = status
        self.error_code = error_code
        self.error_message = error_message
        self.correlation_id = correlation_id
        # Full parsed error body. Server errors carry no credentials; this is
        # what reveals the concrete rejection reason behind a bare error code.
        self.body = body

    def summary(self) -> str:
        parts = [f"{self.method} {self.url} HTTP {self.status}"]
        if self.error_code:
            parts.append(f"code={self.error_code}")
        if self.error_message:
            parts.append(f"msg={str(self.error_message)[:600]}")
        if self.correlation_id:
            parts.append(f"corr={self.correlation_id}")
        if self.body is not None:
            parts.append(f"body={_short_repr(self.body, 600)}")
        return " | ".join(parts)


def _extract_error(body):
    if not isinstance(body, dict):
        return None, None, None
    return (
        body.get("errorCode") or body.get("code"),
        body.get("errorMessage") or body.get("message"),
        body.get("correlationId") or body.get("correlation_id"),
    )


_CORRELATION_HEADERS = (
    "X-Epic-Correlation-Id",
    "X-Epic-Correlation-ID",
    "X-Correlation-Id",
    "Correlation-Id",
)


def _new_correlation_id() -> str:
    return "EOS-" + secrets.token_urlsafe(16)[:22]


def _decode_jwt_payload(token: Optional[str]) -> Optional[dict]:
    if not isinstance(token, str) or not token:
        return None
    parts = token.split(".")
    if len(parts) < 2:
        return None
    segment = parts[1]
    pad = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(segment + pad)
        parsed = json.loads(raw)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_session_id(decoded) -> Optional[str]:
    if not isinstance(decoded, dict):
        return None
    session = decoded.get("session")
    if not isinstance(session, dict):
        return None
    attrs = session.get("attributes")
    if isinstance(attrs, dict):
        sid = attrs.get("sessionId")
        if isinstance(sid, str) and sid:
            return sid
    sid_full = session.get("id")
    if isinstance(sid_full, str) and sid_full:
        return sid_full.split(":", 1)[0]
    return None


def _find_session_key(obj) -> Optional[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if "sessionkey" in kl and isinstance(v, str) and v:
                return v
            found = _find_session_key(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_session_key(item)
            if found:
                return found
    return None


def _short_repr(value, limit: int = 400) -> str:
    try:
        if isinstance(value, str):
            text = value
        else:
            text = json.dumps(value, separators=(",", ":"), default=str)
    except Exception:
        text = repr(value)
    return text[:limit]


_SENSITIVE_KEY_PARTS = ("token", "secret", "signature", "jwt",
                        "authorization", "payload")


def _redact_sensitive(value):
    """Recursively hide anything that could carry an assignment credential."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(part in lowered for part in _SENSITIVE_KEY_PARTS):
                out[key] = "<redacted>"
            else:
                out[key] = _redact_sensitive(item)
        return out
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value


def _ticket_age(entry) -> str:
    # Report the PARTY's time in queue (queue_started_at), which does not reset
    # when the ticket handle is refreshed. Falls back to ticket age.
    started = entry.get("queue_started_at") or entry.get("joined_at")
    if not started:
        return "?"
    return f"{time.monotonic() - started:.0f}s"


async def _request(cog, method, url, *, headers, data, proxy, timeout=None,
                   allow_read_empty=False, ok_statuses=(200,)):
    if timeout is None:
        timeout = REQUEST_TIMEOUT
    call_headers = dict(headers)
    call_headers.setdefault("X-Epic-Correlation-ID", _new_correlation_id())
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        async with cog.http.request(method, url, data=data, headers=call_headers,
                                    proxy=proxy, timeout=timeout) as response:
            status = response.status
            if status == 429 and attempt < RATE_LIMIT_RETRIES:
                await response.read()
                retry_after = response.headers.get("Retry-After")
                try:
                    delay = min(RATE_LIMIT_MAX_BACKOFF, float(retry_after))
                except (TypeError, ValueError):
                    delay = min(RATE_LIMIT_MAX_BACKOFF, 1.0 * (attempt + 1))
                print(f"[EOS 429] {method} {url.split('?')[0][-36:]} rate-limited; "
                      f"backing off {delay:.1f}s ({attempt + 1}/{RATE_LIMIT_RETRIES})")
                await asyncio.sleep(delay)
                continue
            if status not in ok_statuses:
                try:
                    body = await response.json(content_type=None)
                except Exception:
                    body = None
                code, message, corr = _extract_error(body)
                if not corr:
                    for hdr in _CORRELATION_HEADERS:
                        value = response.headers.get(hdr)
                        if value:
                            corr = value
                            break
                raise EOSHTTPError(method=method, url=url, status=status,
                                   error_code=code, error_message=message,
                                   correlation_id=corr, body=body)
            if allow_read_empty or status == 204:
                await response.read()
                return {}
            return await response.json(content_type=None)


async def _game_call(cog, method, path, *, token, proxy, data=None,
                     ok_statuses=(200,)):
    url = FORTNITE_GAME_BASE + path
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "*/*",
               "User-Agent": FORTNITE_GAME_UA}
    return await _request(cog, method, url, headers=headers, data=data,
                          proxy=proxy, allow_read_empty=(method == "POST"),
                          ok_statuses=ok_statuses)


async def _join_game_session(cog, *, eos_token, epic_id_token, fortnite_token,
                             epic_account_id, session_id, proxy):
    short_id = epic_account_id[:8]

    # Steps 1-2 use the opaque Epic account token; mcp-gc verifies it via
    # common.authentication and rejects the EOS token.
    base_token = fortnite_token or eos_token
    if not base_token:
        print(f"[EOS SESSION] {short_id} skip: no game access token")
        return False

    try:
        details = await _game_call(
            cog, "GET", f"/fortnite/api/matchmaking/session/{session_id}",
            token=base_token, proxy=proxy)
        session_key = _find_session_key(details)
        print(f"[EOS SESSION] {short_id} session={session_id} "
              f"sessionKey={'found' if session_key else 'missing'}")
        if not session_key:
            print(f"[EOS SESSION] {short_id} details="
                  f"{_short_repr(details, 600)}")
            return False

        account_info = await _game_call(
            cog, "GET",
            f"/fortnite/api/game/v2/matchmaking/account/"
            f"{epic_account_id}/session/{session_id}",
            token=base_token, proxy=proxy)
        akeys = (sorted(account_info.keys())
                 if isinstance(account_info, dict)
                 else type(account_info).__name__)
        session_token = None
        server_account_id = epic_account_id
        if isinstance(account_info, dict):
            session_token = account_info.get("key")
            server_account_id = account_info.get("accountId") or epic_account_id
        print(f"[EOS SESSION] {short_id} account_keys={akeys} "
              f"session_token={'present' if session_token else 'missing'}")

        # Steps 3-4 go through common.oauth and need a JWT.
        if GAME_AUTH == "session_key":
            step3_token = session_token
        elif GAME_AUTH == "fortnite":
            step3_token = fortnite_token
        elif GAME_AUTH == "eos":
            step3_token = eos_token
        else:
            step3_token = epic_id_token
        step3_token = step3_token or eos_token or epic_id_token or fortnite_token

        token_resp = await _game_call(
            cog, "GET",
            f"/fortnite/api/gamesession/v2/account/{server_account_id}/token/"
            f"{session_id}?sessionKey={session_key}",
            token=step3_token, proxy=proxy)
        tkeys = (sorted(token_resp.keys())
                 if isinstance(token_resp, dict)
                 else type(token_resp).__name__)
        print(f"[EOS SESSION] {short_id} gamesession_keys={tkeys}")

        game_session_token = None
        if isinstance(token_resp, dict):
            for key in ("token", "access_token", "jwt", "sessionToken"):
                value = token_resp.get(key)
                if isinstance(value, str) and value:
                    game_session_token = value
                    break
        join_token = game_session_token or step3_token

        await _game_call(
            cog, "POST",
            f"/fortnite/api/matchmaking/session/{session_id}/join"
            f"?accountId={server_account_id}&sessionKey={session_key}",
            token=join_token, proxy=proxy, data=b"",
            ok_statuses=(200, 204))
        print(f"[EOS SESSION] {short_id} joined session={session_id}")
        return True
    except EOSHTTPError as exc:
        print(f"[EOS SESSION] {short_id} failed: {exc.summary()}")
        return False
    except Exception as exc:
        print(f"[EOS SESSION] {short_id} failed: {type(exc).__name__}")
        return False


def infer_team_size(playlist):
    """Guess TeamSize from the playlist link code (squad/duo/solo)."""
    p = playlist.lower()
    if "squad" in p:
        return "Squad"
    if "duo" in p:
        return "Duo"
    if "solo" in p:
        return "Solo"
    return "Duo"


def infer_ranked(playlist):
    """Playlists with "ranked" in the link code queue in the ranked pool."""
    return "Ranked" if "ranked" in playlist.lower() else "Unranked"


def infer_build_mode(playlist):
    """Zero Build playlists carry "nobuild" in the link code."""
    return "Zero" if "nobuild" in playlist.lower() else "Build"


def join_body(player_id, run, build_id, version, subregions, overrides=None, *,
              party_id=None, party_members=None):
    """Build the join body. Every pool-separating attribute is env-tunable,
    and an optional profile (overrides) can mirror the main client exactly.
    Dynamic per-ticket keys are never overridable."""
    team_size = TEAM_SIZE or infer_team_size(run.playlist)
    ranked = RANKED or infer_ranked(run.playlist)
    build_mode = BUILD_MODE or infer_build_mode(run.playlist)
    attrs = {
        "/Fortnite.com/BattleRoyale/Matchmaking:BuildMode": build_mode,
        "/Fortnite.com/BattleRoyale/Matchmaking:TeamSize": team_size,
        PREFIX + "BuildId": build_id,
        PREFIX + "InputType": INPUT_TYPE,
        PREFIX + "Language": "en",
        PREFIX + "LinkCode": run.playlist,
        PREFIX + "Microphone": MICROPHONE,
        PREFIX + "Platform": PLATFORM,
        PREFIX + "PlatformGroup": PLATFORM_GROUP,
        PREFIX + "PlaylistVersion": int(version),
        PREFIX + "Ranked": ranked,
        PREFIX + "Region": run.region,
        PREFIX + "SocialPartyId": party_id or secrets.token_hex(16),
        PREFIX + "SubRegion": ([run.subregion] if run.subregion
                               else subregions.split(",")),
    }
    if SQUAD_FILL:
        attrs[PREFIX + "SquadFill"] = SQUAD_FILL

    if overrides:
        for key, value in overrides.items():
            if not key.startswith("/") or key in DYNAMIC_KEYS:
                continue
            if value is None:
                attrs.pop(key, None)
            else:
                attrs[key] = str(value)

    if party_members is not None:
        if (not party_id or len(party_members) != 4 or
                len(set(party_members)) != 4 or player_id not in party_members):
            raise ValueError('A party ticket requires a real party and four unique authenticated members')
        # A captured solo/duo profile must not split the explicitly selected squad.
        attrs['/Fortnite.com/BattleRoyale/Matchmaking:TeamSize'] = 'Squad'
        # Preserve the working profile's fill attribute, including explicit
        # omission. Party membership does not justify changing pool attributes.
    return json.dumps({"playerId": player_id, "partyMembers": party_members or [player_id],
                       "attributes": attrs}, separators=(",", ":"))


def _log_ticket_plan(run, tickets):
    """Print the exact pool attributes each ticket will put on the wire.

    Never prints tokens; the EOS access tokens are not part of the body. This
    is the single line that answers "what attributes did the party actually
    queue with" for a live run.
    """
    for entry in tickets:
        try:
            payload = json.loads(entry["body"])
        except Exception:
            continue
        attrs = payload.get("attributes") if isinstance(payload, dict) else {}
        attrs = attrs if isinstance(attrs, dict) else {}
        owner = entry["identity"].product_user_id
        members = payload.get("partyMembers") or []
        print(
            f"[EOS TICKET] owner={str(owner)[:8]} "
            f"playerId={str(payload.get('playerId'))[:8]} "
            f"partyMembers={len(members)} "
            f"SocialPartyId={str(attrs.get(PREFIX + 'SocialPartyId'))[:12]} "
            f"LinkCode={attrs.get(PREFIX + 'LinkCode')} "
            f"Ranked={attrs.get(PREFIX + 'Ranked')} "
            f"BuildMode={attrs.get('/Fortnite.com/BattleRoyale/Matchmaking:BuildMode')} "
            f"TeamSize={attrs.get('/Fortnite.com/BattleRoyale/Matchmaking:TeamSize')} "
            f"PlaylistVersion={attrs.get(PREFIX + 'PlaylistVersion')} "
            f"Region={attrs.get(PREFIX + 'Region')} "
            f"Platform={attrs.get(PREFIX + 'Platform')} "
            f"PlatformGroup={attrs.get(PREFIX + 'PlatformGroup')} "
            f"InputType={attrs.get(PREFIX + 'InputType')} "
            f"SquadFill={attrs.get(PREFIX + 'SquadFill', '<omitted>')}"
        )


async def run_eos_account(cog, interaction, run, account, *, basic_token,
                          deployment_id, proxy, build_id, version, subregions,
                          join_session=True):
    account_id = account["accountId"]
    short_id = account_id[:8]
    members = []
    state = {"ticket_id": None, "joined": False,
             "joined_at": None, "queue_started_at": None}
    matched_this_cycle = False
    stage = "start"
    run.eos_retryable = False
    party_accounts = getattr(run, 'party_accounts', [])
    requeue_gate = getattr(run, 'requeue_gate', None)
    gate_gen = getattr(run, 'gate_gen', 0)
    refresh_gate = getattr(run, 'refresh_gate', None)
    refresh_gen = getattr(run, 'refresh_gen', 0)
    base = f"https://api.epicgames.dev/epic/matchmaking/v2/{deployment_id}/ticket"

    def _headers_for(ident):
        built = {"Authorization": f"Bearer {ident.access_token}",
                 "Content-Type": "application/json"}
        if EOS_MATCHMAKING_UA:
            built["User-Agent"] = EOS_MATCHMAKING_UA
        return built

    async def _auth(acct):
        last = None
        for attempt in range(4):
            try:
                return await authenticate_account(
                    cog.http, account=acct, basic_token=basic_token,
                    deployment_id=deployment_id, proxy=proxy)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last = exc
                if attempt < 3:
                    print(f"[EOS AUTH RETRY] {short_id} {type(exc).__name__}; "
                          f"retry {attempt + 1}/3")
                    await asyncio.sleep(1.5 + attempt)
        raise last

    try:
        stage = "auth"
        identity = await _auth(account)
        identities = [(account, identity)]
        for member in party_accounts[1:]:
            member_identity = await _auth(member)
            identities.append((member, member_identity))

        if party_accounts:
            party = getattr(run, 'party', None)
            if party is not None:
                if not party.intact():
                    raise RuntimeError('Party is no longer complete')
            elif run.stop_event.is_set():
                # EOS party layer: no XMPP party to inspect; the roster is only
                # abandoned when the run is explicitly stopped.
                raise RuntimeError('Party is no longer complete')
            # A real party queues one ticket per member; every ticket carries
            # the same roster and SocialPartyId, differing only in owner and
            # playerId. MM_PARTY_TICKET_MODE=leader restores the previous
            # single-ticket assumption for a controlled A/B comparison.
            owners = identities[:1] if PARTY_TICKET_MODE == "leader" else identities
            roster = [item.product_user_id for _, item in identities]
        else:
            owners = identities[:1]
            roster = None

        # One signed body per member. A party shares ONE ticketId that every
        # member joins AND heartbeats; the real client does exactly this. (The
        # bot previously gave each member its own ticket, which never seats.)
        members = []
        for owner, owner_identity in owners:
            party_options = {}
            if party_accounts:
                party_options = dict(party_id=run.party_id, party_members=roster)
            body = join_body(owner_identity.product_user_id, run, build_id,
                             version, subregions, overrides=load_profile(),
                             **party_options)
            members.append({"account": owner, "identity": owner_identity,
                            "headers": _headers_for(owner_identity), "body": body})
        if run.stop_event.is_set():
            return False

        _log_ticket_plan(run, members)

        async def join_one(m, ticket_id):
            joined_payload = None
            last_exc = None
            for attempt in range(3):
                try:
                    joined_payload = await _request(
                        cog, "POST", f"{base}/join?ticketId={ticket_id}",
                        headers=m["headers"], data=m["body"], proxy=proxy)
                    break
                except (TimeoutError, OSError) as exc:
                    last_exc = exc
                    print(f"[EOS JOIN RETRY] {short_id} attempt {attempt + 1} "
                          f"{type(exc).__name__}")
                    await asyncio.sleep(1.0 + attempt)
            if joined_payload is None:
                raise last_exc if last_exc else RuntimeError("EOS join failed")
            if (not isinstance(joined_payload, dict)
                    or joined_payload.get("ticketId") != ticket_id):
                raise RuntimeError("EOS join returned a different or missing ticketId")
            print(f"[EOS JOIN] {short_id} "
                  f"owner={m['identity'].product_user_id[:8]} "
                  f"ticket={ticket_id} method=POST "
                  f"body={_short_repr(_redact_sensitive(joined_payload), 500)}")

        async def join_all(ticket_id):
            # Sequential joins within a party avoid server-side contention.
            for m in members:
                await join_one(m, ticket_id)

        stage = "join"
        # Wait for every party in the run to be ready, then submit all tickets
        # together so the matchmaker seats the whole pool, not a subset.
        barrier = getattr(run, "ticket_barrier", None)
        pool_clock = getattr(run, "pool_clock", None)
        if barrier is not None and not getattr(run, "tickets_started", False):
            try:
                await asyncio.wait_for(barrier.wait(), timeout=180)
            except (asyncio.TimeoutError, asyncio.BrokenBarrierError):
                pass
            run.tickets_started = True
        if pool_clock is not None and pool_clock.get('started_at') is None:
            pool_clock['started_at'] = time.monotonic()
        state["ticket_id"] = secrets.token_hex(16)
        await join_all(state["ticket_id"])
        state["joined"] = True
        state["joined_at"] = time.monotonic()
        # One shared queue-start for the whole pool so every party's age matches.
        if pool_clock is not None and pool_clock.get('started_at') is not None:
            state["queue_started_at"] = pool_clock['started_at']
        else:
            state["queue_started_at"] = state["joined_at"]

        # Sync every party right after joining so their first heartbeat (and the
        # [EOS STATE] log) happens at the same instant -> identical queue ages.
        hb_barrier = getattr(run, "ws_barrier", None)
        if hb_barrier is not None and not getattr(run, "hb_started", False):
            try:
                await asyncio.wait_for(hb_barrier.wait(), timeout=60)
            except (asyncio.TimeoutError, asyncio.BrokenBarrierError):
                pass
            run.hb_started = True

        run.connected.add(account_id)
        run.queued.add(account_id)
        run.failed.discard(account_id)
        run.errors.pop(account_id, None)
        if party_accounts:
            run.party_state = 'queued as one party'
        await cog.update_status(interaction, run)

        expires_at = time.monotonic() + min(item.expires_in for _, item in identities) - 30
        previous_state = None
        last_liveness = time.monotonic()

        async def heartbeat():
            # EVERY member must heartbeat their lease or the attempt expires;
            # one dict result suffices to read the ticket state.
            results = await asyncio.gather(
                *(_request(
                    cog, HEARTBEAT_METHOD,
                    f"{base}/{state['ticket_id']}/heartbeat",
                    headers=m["headers"], data=None, proxy=proxy)
                  for m in members),
                return_exceptions=True)
            for r in results:
                if isinstance(r, dict):
                    return r
            for r in results:
                if isinstance(r, BaseException):
                    return r
            return None

        while not run.stop_event.is_set():
            if time.monotonic() >= expires_at:
                raise RuntimeError("EOS token nearing expiry; stop and restart this run")

            # A match by any party arms the shared gate. Keep queueing and
            # heartbeating normally until it fires, then drop and requeue with
            # the rest of the pool (do not stop the remaining queues early).
            if (requeue_gate is not None
                    and requeue_gate['gen'] != gate_gen
                    and requeue_gate['event'] is not None
                    and requeue_gate['event'].is_set()):
                gate_gen = requeue_gate['gen']
                run.gate_gen = gate_gen
                run.gate_requeue = True
                break

            # Rotate the shared ticket handle before its ~120s TTL. With a
            # refresh gate every party rotates on the same beat, so the pool is
            # never partially in/out of step.
            due = time.monotonic() - state["joined_at"] >= TICKET_RENEW_AT
            if refresh_gate is not None:
                if due and (refresh_gate['event'] is None
                            or refresh_gate['event'].is_set()):
                    _arm_refresh_gate(refresh_gate)
                if refresh_gate['gen'] != refresh_gen:
                    event = refresh_gate['event']
                    if event is not None:
                        try:
                            await asyncio.wait_for(event.wait(), timeout=5)
                        except asyncio.TimeoutError:
                            pass
                    refresh_gen = refresh_gate['gen']
                    run.refresh_gen = refresh_gen
                    due = True
            if due:
                old_id = state["ticket_id"]
                new_id = secrets.token_hex(16)
                await join_all(new_id)
                state["ticket_id"] = new_id
                state["joined_at"] = time.monotonic()
                print(f"[EOS REFRESH] {short_id} queue={_ticket_age(state)} "
                      f"ticket {old_id[:8]}->{new_id[:8]} "
                      f"(shared ticket rotated, same party/queue)")
                try:
                    await _request(
                        cog, CLOSE_METHOD, f"{base}/{old_id}/close",
                        headers=members[0]["headers"], data=None, proxy=proxy,
                        allow_read_empty=_CLOSE_READ_EMPTY)
                except Exception:
                    pass

            stage = "heartbeat"
            result = await heartbeat()
            if isinstance(result, EOSHTTPError):
                if result.status == 429:
                    # Rate-limited even after backoff: keep the ticket and try
                    # again next cycle instead of dropping the party.
                    print(f"[EOS HB RATE] {short_id} still rate-limited; "
                          f"keeping ticket, retrying next cycle")
                    await asyncio.sleep(HEARTBEAT_INTERVAL)
                    continue
                print(f"[EOS HB FAIL] {short_id} age={_ticket_age(state)} "
                      f"{result.summary()}")
                raise result
            if isinstance(result, BaseException):
                raise result

            current = result.get("ticketState") if isinstance(result, dict) else None
            detail = result.get("terminalStateDetail") if isinstance(result, dict) else None
            if current != previous_state:
                print(f"[EOS STATE] {short_id} age={_ticket_age(state)} "
                      f"ticket={state['ticket_id']} state={str(current)[:80]} "
                      f"detail={str(detail)[:80]} "
                      f"body={_short_repr(_redact_sensitive(result), 400)}")
                previous_state = current

            now = time.monotonic()
            if now - getattr(run, "last_embed_at", 0.0) >= EMBED_REFRESH_INTERVAL:
                run.last_embed_at = now
                await cog.update_status(interaction, run)

            if current == "MATCH_ASSIGNED":
                run.matched.add(account_id)
                run.queued.discard(account_id)
                run.assignments += 1
                matched_this_cycle = True

                decoded = None
                if isinstance(detail, dict):
                    decoded = _decode_jwt_payload(detail.get("payload"))

                session_id = _extract_session_id(decoded)
                match_id = None
                if isinstance(decoded, dict):
                    match = decoded.get("match")
                    if isinstance(match, dict):
                        match_id = match.get("matchId")

                print(f"[EOS MATCH] {short_id} ticket={state['ticket_id']} "
                      f"assignments={run.assignments} session={session_id} match={match_id}")

                if session_id:
                    run.session_id = session_id
                if match_id:
                    run.match_id = match_id

                if session_id and join_session:
                    stage = "session"
                    for member, member_identity in identities:
                        await _join_game_session(
                            cog, eos_token=member_identity.access_token,
                            epic_id_token=member_identity.epic_id_token,
                            fortnite_token=getattr(member_identity, 'fortnite_access_token', '') or '',
                            epic_account_id=member['accountId'],
                            session_id=session_id, proxy=proxy)
                elif session_id:
                    print(f"[EOS SESSION] {short_id} matched; session join skipped (churn)")
                else:
                    print(f"[EOS SESSION] {short_id} no sessionId in payload")

                if requeue_gate is not None:
                    # This match triggers the whole-pool requeue: arm the gate
                    # and wait for it so this party drops and re-joins with all
                    # the others at the same moment.
                    _arm_requeue_gate(requeue_gate, REQUEUE_GATE_DELAY)
                    gate_gen = requeue_gate['gen']
                    event = requeue_gate['event']
                    if event is not None:
                        try:
                            await asyncio.wait_for(event.wait(),
                                                   timeout=REQUEUE_GATE_DELAY + 5)
                        except asyncio.TimeoutError:
                            pass
                    run.gate_gen = gate_gen
                    run.gate_requeue = True

                break

            if current not in ("MATCHMAKING", None):
                reason = None
                if isinstance(detail, dict):
                    decoded = _decode_jwt_payload(detail.get("payload"))
                    if isinstance(decoded, dict):
                        keys = ("failureReason", "reason", "failedReason",
                                "errorCode", "errorMessage", "message", "result",
                                "matchmakingFailureReason", "state", "type",
                                "playlistName", "regionId", "bucketId")
                        reason = {k: decoded[k] for k in keys if k in decoded}
                        if not reason:
                            reason = {k: decoded[k] for k in list(decoded)[:15]}
                print(f"[EOS FAILED] {short_id} state={str(current)[:80]} "
                      f"reason={reason}; replacing ticket and requeueing")
                # Bad/expired ticket: replace it instead of stopping the party.
                run.gate_requeue = True
                break

            if not run.stop_event.is_set():
                now = time.monotonic()
                if now - last_liveness >= LIVENESS_LOG_INTERVAL:
                    last_liveness = now
                    print(f"[EOS HB] {short_id} {len(members)} member(s) on 1 shared ticket alive")

            waiters = [asyncio.ensure_future(run.stop_event.wait()),
                       asyncio.ensure_future(asyncio.sleep(HEARTBEAT_INTERVAL))]
            if requeue_gate is not None and requeue_gate['event'] is not None:
                waiters.append(asyncio.ensure_future(requeue_gate['event'].wait()))
            if refresh_gate is not None and refresh_gate['event'] is not None:
                waiters.append(asyncio.ensure_future(refresh_gate['event'].wait()))
            try:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in waiters:
                    waiter.cancel()

    except EOSHTTPError as exc:
        # Surface every EOS failure, including the ~120s ticket expiry, instead
        # of silently re-queuing.
        run.eos_retryable = (stage == 'heartbeat' and exc.status == 404 and
                            exc.error_code in {
                                'matchmaking_service_error.ticket_heartbeat_failure.200007',
                                'ticket_not_found',
                            })
        run.failed.add(account_id)
        run.errors[account_id] = f"{short_id}: [{stage}] {exc.summary()}"
        print(f"[EOS ERROR] {run.errors[account_id]}")
    except Exception as exc:
        run.failed.add(account_id)
        if isinstance(exc, (RuntimeError, ValueError)):
            detail = str(exc)
        elif isinstance(exc, TimeoutError):
            detail = f"TimeoutError ({type(exc).__module__}.{type(exc).__name__})"
        else:
            detail = type(exc).__name__
        run.errors[account_id] = f"{short_id}: [{stage}] {detail}"
        print(f"[EOS ERROR] {run.errors[account_id]}")
    finally:
        run.connected.discard(account_id)
        run.queued.discard(account_id)
        close_id = state.get("ticket_id")
        if state.get("joined") and close_id and members:
            try:
                await _request(
                    cog, CLOSE_METHOD, f"{base}/{close_id}/close",
                    headers=members[0]["headers"], data=None, proxy=proxy,
                    allow_read_empty=_CLOSE_READ_EMPTY)
                print(f"[EOS CLOSE] {short_id} ticket={close_id} confirmed")
            except EOSHTTPError as exc:
                if exc.status == 404:
                    print(f"[EOS CLOSE] {short_id} ticket={close_id} released (404)")
                else:
                    print(f"[EOS CLOSE FAIL] {short_id} {exc.summary()}")
            except Exception as exc:
                print(f"[EOS CLOSE FAIL] {short_id} {type(exc).__name__}")
        await cog.update_status(interaction, run)

    return matched_this_cycle
