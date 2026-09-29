import asyncio
import base64
import hashlib
import json
import os
import ssl
import secrets
import time
from collections import deque
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from eos_auth import authenticate_account
from party_rank import lookup_party_rank
from party_control import FortniteParty, PartyError, describe_failure, load_party_library, resolve_members
from eos_queue import (
    CAPTURED_PLAYLIST,
    EOSHTTPError,
    EOS_MATCHMAKING_UA,
    _decode_jwt_payload,
    _extract_session_id,
    _request,
    join_body,
    load_profile,
    run_eos_account,
)

# ============================================================
# FORTNITE MM BOT — CHURN MODE
# ============================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
LEGACY_DEVICE_AUTH_FILE = os.path.join(BASE_DIR, "lobby_device_auth.json")
PRESETS_FILE = os.path.join(BASE_DIR, "presets.json")
HISTORY_FILE = os.path.join(BASE_DIR, "mm_history.json")

FORTNITE_BASIC_TOKEN = os.getenv("FORTNITE_BASIC_TOKEN", "").strip()
if not FORTNITE_BASIC_TOKEN:
    raise RuntimeError("FORTNITE_BASIC_TOKEN is not configured in .env")

ACCOUNT_OAUTH_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/oauth/token"
MM_BASE = "https://mcp-gc.live.fngw.ol.epicgames.com"

FORTNITE_BUILD_ID = os.getenv("FORTNITE_BUILD_ID", "57379872").strip() or "57379872"
FORTNITE_PLAYLIST_VERSION = os.getenv("FORTNITE_PLAYLIST_VERSION", "1").strip() or "1"
FORTNITE_USER_AGENT = os.getenv(
    "FORTNITE_USER_AGENT",
    "Fortnite/++Fortnite+Release-42.20-CL-57379872 Windows/10.0.26200.1.768.64bit",
).strip()

DEFAULT_PLAYLIST = os.getenv("DEFAULT_PLAYLIST", "playlist_nobuildsolo").strip() or "playlist_nobuildsolo"
DEFAULT_REGION = os.getenv("DEFAULT_REGION", "EU").strip().upper() or "EU"
DEFAULT_SUBREGION = os.getenv("DEFAULT_SUBREGION", "").strip() or ""

MAX_MM_BOTS = max(1, min(int(os.getenv("MAX_MM_BOTS", "100")), 100))
MM_PERSISTENT_POOL = os.getenv("MM_PERSISTENT_POOL", "true").strip().lower() not in {"0", "false", "no", "off"}
MM_REQUEUE_DELAY = max(2.0, float(os.getenv("MM_REQUEUE_DELAY", "5")))
MM_SYNC_TIMEOUT = max(1.0, float(os.getenv("MM_SYNC_TIMEOUT", "20")))
MM_ERROR_RETRY_DELAY = max(3.0, float(os.getenv("MM_ERROR_RETRY_DELAY", "8")))
# Retry forming a party on transient errors (e.g. DNS getaddrinfo failures).
PARTY_OPEN_ATTEMPTS = max(1, int(os.getenv("MM_PARTY_OPEN_ATTEMPTS", "4")))
PARTY_OPEN_RETRY_DELAY = max(0.0, float(os.getenv("MM_PARTY_OPEN_RETRY_DELAY", "2")))

# CHURN MODE (default ON): once a bot gets matched/Play, it immediately drops
# the WS and requeues. Set MM_CHURN=false to hold positions after match.
MM_CHURN = os.getenv("MM_CHURN", "true").strip().lower() not in {"0", "false", "no", "off"}

# In churn mode, if a match ID arrives but no Play event within this many
# seconds, drop and requeue. (Safety net if the matchmaker stalls.)
MM_MATCH_TIMEOUT = max(15.0, float(os.getenv("MM_MATCH_TIMEOUT", "60")))

FIDDLER_PROXY = os.getenv("FIDDLER_PROXY", "").strip() or None
FIDDLER_CA_CERT = os.getenv("FIDDLER_CA_CERT", "").strip()
MM_TRANSPORT = os.getenv("MM_TRANSPORT", "legacy").strip().lower()
# Parties must use the legacy MCP/WebSocket transport: its ticket carries
# partyPlayerIds + player.option.partyId, which the EOS v2 ticket body cannot
# express. The EOS path is kept for `MM_PARTY_TRANSPORT=eos` experiments.
MM_PARTY_TRANSPORT = os.getenv("MM_PARTY_TRANSPORT", "legacy").strip().lower()
# Party layer for /mmparty + /runall:
#   "fortnitepy" (default) — persistent XMPP party + party matchmaking meta,
#     the proven party path (see PARTY_README.md).
#   "eos" — no fortnitepy/XMPP. Queue the roster purely as EOS tickets (shared
#     SocialPartyId + partyMembers, all members join/heartbeat one ticket).
#     Experimental: the EOS ticket body cannot carry the party matchmaking
#     meta, so this may not seat as a group. A/B switch.
MM_PARTY_LAYER = os.getenv("MM_PARTY_LAYER", "fortnitepy").strip().lower() or "fortnitepy"
EOS_BASIC_TOKEN = os.getenv("EOS_BASIC_TOKEN", "").strip()
EOS_DEPLOYMENT_ID = "62a9473a2dca46b29ccf17577fcf42d7"

ALLOWED_USERS: Set[int] = {
    int(x.strip())
    for x in os.getenv("DISCORD_OWNER_IDS", "").split(",")
    if x.strip().isdigit()
}

# Account claim registry
_ACCOUNT_CLAIMS: Dict[str, str] = {}
_ACCOUNT_CLAIMS_LOCK: Optional[asyncio.Lock] = None


def _claims_lock() -> asyncio.Lock:
    global _ACCOUNT_CLAIMS_LOCK
    if _ACCOUNT_CLAIMS_LOCK is None:
        _ACCOUNT_CLAIMS_LOCK = asyncio.Lock()
    return _ACCOUNT_CLAIMS_LOCK


async def _claim_account(account_id: str, run_id: str) -> bool:
    async with _claims_lock():
        current = _ACCOUNT_CLAIMS.get(account_id)
        if current and current != run_id:
            return False
        _ACCOUNT_CLAIMS[account_id] = run_id
        return True


async def _release_account(account_id: str, run_id: str) -> None:
    async with _claims_lock():
        if _ACCOUNT_CLAIMS.get(account_id) == run_id:
            _ACCOUNT_CLAIMS.pop(account_id, None)


def _is_claimed_by_other(account_id: str, run_id: str) -> bool:
    current = _ACCOUNT_CLAIMS.get(account_id)
    return bool(current and current != run_id)


REGION_CHOICES = [
    app_commands.Choice(name="EU", value="EU"),
    app_commands.Choice(name="NAE", value="NAE"),
    app_commands.Choice(name="NAC", value="NAC"),
    app_commands.Choice(name="NAW", value="NAW"),
    app_commands.Choice(name="BR", value="BR"),
    app_commands.Choice(name="OCE", value="OCE"),
    app_commands.Choice(name="ME", value="ME"),
    app_commands.Choice(name="ASIA", value="ASIA"),
]

SUBREGION_CHOICES = [
    app_commands.Choice(name="None (Use Default)", value=""),
    app_commands.Choice(name="GB — Great Britain", value="GB"),
    app_commands.Choice(name="FR — France", value="FR"),
    app_commands.Choice(name="DE — Germany", value="DE"),
    app_commands.Choice(name="IL — Israel", value="IL"),
    app_commands.Choice(name="VA — Virginia", value="VA"),
    app_commands.Choice(name="OH — Ohio", value="OH"),
    app_commands.Choice(name="IA — Iowa", value="IA"),
    app_commands.Choice(name="BAH — Bahrain", value="BAH"),
    app_commands.Choice(name="TX — Texas", value="TX"),
    app_commands.Choice(name="MX — Mexico", value="MX"),
    app_commands.Choice(name="NCAL — N. California", value="NCAL"),
    app_commands.Choice(name="OR — Oregon", value="OR"),
    app_commands.Choice(name="SAO — São Paulo", value="SAO"),
    app_commands.Choice(name="TOK — Tokyo", value="TOK"),
    app_commands.Choice(name="MUM — Mumbai", value="MUM"),
    app_commands.Choice(name="SYD — Sydney", value="SYD"),
]

ALL_SUBREGIONS = "GB,FR,DE,IL,VA,OH,IA,BAH,TX,MX,NCAL,OR,SAO,TOK,MUM,SYD"


def _mm_log_time() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_ws_log(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(part in lowered for part in ("authorization", "accesstoken", "access_token", "refresh_token", "signature", "secret", "jwt")):
                out[key] = "<redacted>"
            else:
                out[key] = _safe_ws_log(item)
        return out
    if isinstance(value, list):
        return [_safe_ws_log(item) for item in value]
    return value


def _first(mapping: Dict[str, Any], *names: str) -> Optional[str]:
    for name in names:
        value = mapping.get(name)
        if value:
            return str(value)
    return None


def normalize_account(raw: Dict[str, Any]) -> Optional[Dict[str, str]]:
    account_id = _first(raw, "accountId", "account_id")
    device_id = _first(raw, "deviceId", "device_id")
    secret = _first(raw, "secret")
    if not account_id or not device_id or not secret:
        return None
    result = {"accountId": account_id, "deviceId": device_id, "secret": secret}
    account_name = _first(raw, "accountName", "displayName", "display_name")
    if account_name:
        result["accountName"] = account_name
    return result


def load_accounts() -> List[Dict[str, str]]:
    accounts: List[Dict[str, str]] = []
    if os.path.exists(ACCOUNTS_FILE):
        try:
            with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw_accounts = data if isinstance(data, list) else data.get("accounts", [])
            for raw in raw_accounts:
                if isinstance(raw, dict):
                    account = normalize_account(raw)
                    if account:
                        accounts.append(account)
        except Exception as exc:
            print("[MM] Failed to read accounts.json.")
    if not accounts and os.path.exists(LEGACY_DEVICE_AUTH_FILE):
        try:
            with open(LEGACY_DEVICE_AUTH_FILE, "r", encoding="utf-8") as f:
                legacy = json.load(f)
            account = normalize_account(legacy)
            if account:
                accounts.append(account)
        except Exception as exc:
            print("[MM] Failed to read legacy device-auth file.")
    return accounts


PARTIES_FILE = os.path.join(BASE_DIR, "parties.json")


def load_party_presets():
    """Read parties.json -> (list of 4-account groups, default playlist, region)."""
    if not os.path.exists(PARTIES_FILE):
        raise PartyError('parties.json was not found next to lobby_bot.py.')
    try:
        with open(PARTIES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        raise PartyError('parties.json could not be read.')
    raw = data.get("parties", data) if isinstance(data, dict) else data
    if not isinstance(raw, list) or not raw:
        raise PartyError('parties.json has no parties.')
    accounts = load_accounts()
    groups = []
    for entry in raw:
        if isinstance(entry, dict):
            entry = entry.get("members", [])
        if not isinstance(entry, list) or len(entry) != 4:
            raise PartyError('Each party in parties.json must list exactly 4 accounts.')
        groups.append(resolve_members(accounts, [str(x) for x in entry]))
    default_playlist = (data.get("playlistid") if isinstance(data, dict) else None) or None
    default_region = (data.get("region") if isinstance(data, dict) else None) or None
    return groups, default_playlist, default_region


def load_history() -> List[Dict[str, Any]]:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def append_history(entry: Dict[str, Any]):
    history = load_history()
    history.append(entry)
    if len(history) > 100:
        history = history[-100:]
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)


def calc_checksum(payload: str, signature: str) -> str:
    plaintext = payload[10:20] + "Don'tMessWithMMS" + signature[2:10]
    digest = hashlib.sha1(plaintext.encode("utf-16le")).digest()
    return digest[2:10].hex().upper()


def get_progress_bar(current: int, total: int, length: int = 10) -> str:
    filled = int(length * current / total) if total > 0 else 0
    bar = "█" * filled + "░" * (length - filled)
    return f"`[{bar}]` {current}/{total}"


def get_galaxy_color(state: str) -> discord.Color:
    colors = {
        "idle": discord.Color.from_rgb(30, 0, 60),
        "connecting": discord.Color.from_rgb(70, 20, 140),
        "connected": discord.Color.from_rgb(30, 80, 200),
        "queued": discord.Color.from_rgb(0, 150, 180),
        "matching": discord.Color.from_rgb(0, 200, 150),
        "matched": discord.Color.from_rgb(0, 230, 90),
        "complete": discord.Color.from_rgb(100, 255, 150),
        "error": discord.Color.from_rgb(220, 80, 80),
    }
    return colors.get(state, discord.Color.blurple())


def make_run_id(region: str, subregion: str) -> str:
    return f"{region}:{subregion or 'ALL'}#{secrets.token_hex(2).upper()}"


_RANK_TIER = {'Bronze': 0, 'Silver': 1, 'Gold': 2, 'Platinum': 3, 'Diamond': 4,
              'Elite': 5, 'Champion': 6, 'Unreal': 7}
_RANK_DIV = {'I': 0, 'II': 1, 'III': 2}


def rank_score(label):
    """Sortable (tier, division) score, or None for Unknown/missing."""
    if not isinstance(label, str) or label in ('', 'Unknown'):
        return None
    if label == 'Unranked':
        return (-1, 0)
    parts = label.split()
    tier = _RANK_TIER.get(parts[0])
    if tier is None:
        return None
    return (tier, _RANK_DIV.get(parts[1], 0) if len(parts) > 1 else 0)


@dataclass
class MMRun:
    run_id: str
    total: int
    playlist: str
    region: str
    subregion: str
    started_at: float = field(default_factory=time.monotonic)
    connected: Set[str] = field(default_factory=set)
    queued: Set[str] = field(default_factory=set)
    matched: Set[str] = field(default_factory=set)
    played: Set[str] = field(default_factory=set)
    failed: Set[str] = field(default_factory=set)
    sessions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    grouping: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    match_id: Optional[str] = None
    session_id: Optional[str] = None
    match_started_at: Optional[float] = None
    errors: Dict[str, str] = field(default_factory=dict)
    tasks: List[asyncio.Task] = field(default_factory=list)
    sockets: Dict[str, aiohttp.ClientWebSocketResponse] = field(default_factory=dict)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    edit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    assignments: int = 0
    requeues: int = 0
    recovered: int = 0
    last_embed_at: float = 0.0
    ticket_barrier: Optional[asyncio.Barrier] = None
    ws_barrier: Optional[asyncio.Barrier] = None
    requeue_gate: Optional[dict] = None
    gate_gen: int = 0
    gate_requeue: bool = False
    refresh_gate: Optional[dict] = None
    refresh_gen: int = 0
    pool_clock: Optional[dict] = None
    party_accounts: List[Dict[str, str]] = field(default_factory=list, repr=False)
    party_id: Optional[str] = None
    party: Any = field(default=None, repr=False)
    party_state: str = "forming"
    eos_retryable: bool = False
    transport: Optional[str] = None
    rank_display: Dict[str, Any] = field(default_factory=lambda: {
        'label': 'Unknown', 'members': {}, 'checked': None, 'note': 'Waiting for rank lookup.'})


class LobbyBot(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.active_runs: Dict[int, Dict[str, MMRun]] = {}
        self.presets: Dict[int, Dict[str, Dict[str, Any]]] = {}
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=None)
        self.mm_ssl_context = ssl.create_default_context()
        if FIDDLER_PROXY and FIDDLER_CA_CERT:
            cert_path = os.path.join(BASE_DIR, FIDDLER_CA_CERT)
            self.mm_ssl_context.load_verify_locations(cafile=cert_path)
            print(f"[FIDDLER] Loaded trusted proxy certificate: {cert_path}")
        self.http = aiohttp.ClientSession(
            timeout=timeout,
            connector=aiohttp.TCPConnector(ssl=self.mm_ssl_context),
        )

    def allowed(self, user_id: int) -> bool:
        return not ALLOWED_USERS or user_id in ALLOWED_USERS

    async def cog_load(self):
        if MM_TRANSPORT not in {"legacy", "eos"}:
            raise ValueError("MM_TRANSPORT must be legacy or eos")
        if MM_PARTY_LAYER not in {"fortnitepy", "eos"}:
            raise ValueError("MM_PARTY_LAYER must be fortnitepy or eos")
        if MM_PARTY_LAYER == "eos":
            print("[MM PARTY] EOS party layer: no fortnitepy/XMPP party; the "
                  "roster is queued as EOS tickets only.")
        if MM_TRANSPORT == "eos":
            if not EOS_BASIC_TOKEN:
                raise ValueError("EOS_BASIC_TOKEN is required for EOS mode")
            print("[EOS] Experimental Fiddler-controlled join/heartbeat mode enabled.")
            print(f"[EOS] Captured playlist supported: {CAPTURED_PLAYLIST}")
        if not FIDDLER_PROXY:
            print("[FIDDLER] Disabled: FIDDLER_PROXY is not configured.")
            return

        writer = None
        try:
            proxy = urlsplit(FIDDLER_PROXY)
            if proxy.scheme not in {"http", "https"} or not proxy.hostname:
                raise ValueError("Invalid proxy URL")
            port = proxy.port or (443 if proxy.scheme == "https" else 80)
            address = f"{proxy.hostname}:{port}"
            print(f"[FIDDLER] Checking proxy at {address}...")
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(proxy.hostname, port), timeout=5.0
            )
            print(f"[FIDDLER] Connected to proxy port at {address} (TCP check passed).")
            print("[FIDDLER] Lobby requests will use this proxy; HTTPS forwarding is not yet verified.")
        except Exception as exc:
            print(f"[FIDDLER] Proxy check failed ({type(exc).__name__}). Check Fiddler and its address/port.")
        finally:
            if writer is not None:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                except Exception:
                    pass

    async def cog_unload(self):
        for user_runs in list(self.active_runs.values()):
            for run in list(user_runs.values()):
                await self.stop_run(run, save_history=False)
        await self.http.close()

    async def authenticate_device(self, account: Dict[str, str]) -> str:
        form = {
            "grant_type": "device_auth",
            "device_id": account["deviceId"],
            "account_id": account["accountId"],
            "secret": account["secret"],
        }
        headers = {
            "Authorization": f"Basic {FORTNITE_BASIC_TOKEN}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        async with self.http.post(
            ACCOUNT_OAUTH_URL,
            data=form,
            headers=headers,
            proxy=FIDDLER_PROXY,
        ) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                raise RuntimeError(body.get("errorMessage") or body.get("errorCode") or f"OAuth HTTP {response.status}")
            token = body.get("access_token")
            if not token:
                raise RuntimeError("Epic OAuth response did not include access_token")
            return token

    async def get_ticket(self, account: Dict[str, str], token: str, playlist: str, region: str, subregion: str, *, party_id=None, party_members=None) -> Dict[str, Any]:
        playlist = playlist.lower()
        party_id = party_id or f"{secrets.token_hex(16)}-{FORTNITE_BUILD_ID}-default"
        subregions_param = subregion if subregion else ALL_SUBREGIONS

        query = {
            "partyPlayerIds": ",".join(party_members or [account["accountId"]]),
            "bucketId": f"{FORTNITE_BUILD_ID}:{FORTNITE_PLAYLIST_VERSION}:{region}:{playlist}",
            "player.platform": "Windows",
            "player.subregions": subregions_param,
            "player.option.playlist": playlist,
            "player.option.regionId": region,
            "player.option.buildId": FORTNITE_BUILD_ID,
            "player.option.hotfixId": "1",
            "player.option.groupId": "All",
            "player.option.linkCode": playlist,
            "party.WIN": "true",
            "input.KBM": "true",
            "player.input": "KBM",
            "player.option.microphoneEnabled": "true",
            "player.option.uiLanguage": "en",
            "player.option.crossplayOptOut": "false",
            "player.option.preserveSquad": "true" if party_members else "false",
            "player.option.privateMMS": "false",
            "player.option.fillTeam": "false",
            "player.option.partyId": party_id,
            "player.option.splitScreen": "false",
        }

        url = (
            f"{MM_BASE}/fortnite/api/game/v2/matchmakingservice/ticket/player/"
            f"{account['accountId']}?{urlencode(query)}"
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": FORTNITE_USER_AGENT,
            "Accept": "*/*",
        }

        account_name = account.get("accountName") or account["accountId"][:8]
        short_id = account["accountId"][:8]
        comparable = {
            "bucketId": query["bucketId"],
            "player.subregions": query["player.subregions"],
            "playlist": playlist,
            "region": region,
            "subregion": subregion or "ALL",
        }
        print(f"[MM TICKET] {account_name} ({short_id}) run={region}:{subregion or 'ALL'} params={json.dumps(comparable, ensure_ascii=False)}")

        async with self.http.get(url, headers=headers, proxy=FIDDLER_PROXY) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                code = body.get("errorCode") if isinstance(body, dict) else None
                message = body.get("errorMessage") if isinstance(body, dict) else None
                print(f"[MM TICKET ERROR] {account_name} ({short_id}) HTTP {response.status}: {code or 'request_failed'}")
                raise RuntimeError(code or f"Ticket HTTP {response.status}")
            for key in ("payload", "signature", "serviceUrl", "ticketType"):
                if not body.get(key):
                    raise RuntimeError(f"Ticket missing {key}")
            return body

    async def get_matchmaking_session(self, account: Dict[str, str], token: str, session_id: str) -> Dict[str, Any]:
        url = f"{MM_BASE}/fortnite/api/matchmaking/session/{session_id}"
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": FORTNITE_USER_AGENT,
            "Accept": "*/*",
            "Content-Type": "application/json",
        }
        async with self.http.get(url, headers=headers, proxy=FIDDLER_PROXY) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                raise RuntimeError(f"Session HTTP {response.status}")
            if not isinstance(body, dict):
                raise RuntimeError("Session response not JSON")
            attrs = body.get("attributes") or {}
            return {
                "id": body.get("id") or session_id,
                "serverAddress": body.get("serverAddress") or attrs.get("SERVERADDRESS_s"),
                "serverPort": body.get("serverPort"),
                "subregion": attrs.get("SUBREGION_s"),
            }

    def build_embed(self, run: MMRun) -> discord.Embed:
        elapsed = time.monotonic() - run.started_at
        elapsed_str = f"{int(elapsed//60)}m {int(elapsed%60)}s"

        if run.matched:
            state = "matched"
        elif run.queued:
            state = "queued"
        elif run.connected:
            state = "connected"
        elif run.failed and not run.connected:
            state = "error"
        else:
            state = "connecting"

        color = get_galaxy_color(state)

        title = f"🌌 MM: {run.run_id}"
        embed = discord.Embed(title=title, color=color)

        progress_conn = get_progress_bar(len(run.connected), run.total)
        progress_queue = get_progress_bar(len(run.queued), run.total)
        progress_match = get_progress_bar(len(run.matched), run.total)

        embed.add_field(name="🎵 Playlist", value=f"`{run.playlist}`", inline=False)
        if run.party_accounts:
            names = [discord.utils.escape_markdown(a.get('accountName') or a['accountId'][:8])
                     for a in run.party_accounts]
            embed.add_field(name="Party", value=(f"Leader: {names[0]}\nMembers: " +
                            ", ".join(names[1:]) + f"\nState: {run.party_state}")[:1024], inline=False)
            rank = run.rank_display
            lines = [f"**{rank['label']}**", rank['note']]
            for account, name in zip(run.party_accounts, names):
                lines.append(f"{name}: {rank['members'].get(account['accountId'], 'Unknown')}")
            if rank.get('checked'):
                lines.append(f"Checked {rank['checked']}")
            embed.add_field(name='🏅 Party rank', value='\n'.join(lines)[:1024], inline=False)
        embed.add_field(name="🌍 Region", value=f"`{run.region}`", inline=True)
        embed.add_field(name="📍 Subregion", value=f"`{run.subregion or 'ALL'}`", inline=True)

        embed.add_field(name="🔌 Connected", value=progress_conn, inline=True)
        embed.add_field(name="⏳ Queued", value=progress_queue, inline=True)
        embed.add_field(name="✅ Matched", value=progress_match, inline=True)

        embed.add_field(name="🎮 Played", value=f"`{len(run.played)}`", inline=True)
        embed.add_field(name="❌ Failed", value=f"`{len(run.failed)}`", inline=True)
        embed.add_field(name="⏱️ Elapsed", value=f"`{elapsed_str}`", inline=True)

        if MM_PERSISTENT_POOL:
            embed.add_field(name="📊 Assignments", value=f"`{run.assignments}`", inline=True)
            embed.add_field(name="🔄 Requeues", value=f"`{run.requeues}`", inline=True)
            if run.recovered:
                embed.add_field(name="🛡️ Recovered", value=f"`{run.recovered}`", inline=True)

        if run.match_id:
            embed.add_field(name="🏆 Match ID", value=f"`{run.match_id[:24]}…`", inline=False)

        if run.errors:
            recent = list(run.errors.values())[-2:]
            limit = 480 if run.party_accounts else 100
            embed.add_field(name="⚠️ Recent Errors", value="\n".join(f"• {e[:limit]}" for e in recent) or "None", inline=False)

        return embed

    def build_pool_embed(self, user_id: int) -> discord.Embed:
        """One aggregate embed for ALL active runs: totals + min/max rank, no names."""
        runs = list(self.active_runs.get(user_id, {}).values())
        queued = sum(len(r.queued) for r in runs)
        matched = sum(len(r.matched) for r in runs)
        played = sum(len(r.played) for r in runs)
        failed = sum(len(r.failed) for r in runs)
        scored = []
        for r in runs:
            display = getattr(r, 'rank_display', None) or {}
            for label in (display.get('members') or {}).values():
                score = rank_score(label)
                if score is not None:
                    scored.append((score, label))
        scored.sort(key=lambda item: item[0])
        min_rank = scored[0][1] if scored else 'Unknown'
        max_rank = scored[-1][1] if scored else 'Unknown'
        embed = discord.Embed(title='🌌 MM pool', color=get_galaxy_color('queued'))
        embed.add_field(name='⏳ Queued', value=f'`{queued}`', inline=True)
        embed.add_field(name='✅ Matched', value=f'`{matched}`', inline=True)
        embed.add_field(name='🎮 Played', value=f'`{played}`', inline=True)
        if failed:
            embed.add_field(name='❌ Failed', value=f'`{failed}`', inline=True)
        embed.add_field(name='📉 Min rank', value=min_rank, inline=True)
        embed.add_field(name='📈 Max rank', value=max_rank, inline=True)
        if runs:
            embed.add_field(name='🎵 Playlist', value=f'`{runs[0].playlist}`', inline=False)
        return embed

    async def update_status(self, interaction: discord.Interaction, run: MMRun) -> None:
        if run.party_accounts:
            leader_id = run.party_accounts[0]['accountId']
            members = {a['accountId'] for a in run.party_accounts}
            # One group ticket represents all four accounts, not four solo queues.
            for name in ('connected', 'queued', 'matched', 'played', 'failed'):
                state = getattr(run, name)
                if leader_id in state:
                    state.update(members)
                else:
                    state.difference_update(members)
        async with run.edit_lock:
            try:
                await interaction.edit_original_response(
                    embed=self.build_embed(run), content=None)
            except discord.HTTPException:
                pass

    async def run_account(self, interaction: discord.Interaction, run: MMRun, account: Dict[str, str]) -> None:
        account_id = account["accountId"]
        short_id = account_id[:8]

        if not await _claim_account(account_id, run.run_id):
            return

        transport = run.transport or MM_TRANSPORT
        try:
            if transport == "eos":
                # Re-queue after every MATCH_ASSIGNED. A match by ANY party in
                # the pool triggers a synchronized requeue of every party.
                while not run.stop_event.is_set():
                    matched = await run_eos_account(
                        self, interaction, run, account,
                        basic_token=EOS_BASIC_TOKEN,
                        deployment_id=EOS_DEPLOYMENT_ID,
                        proxy=FIDDLER_PROXY,
                        build_id=FORTNITE_BUILD_ID,
                        version=FORTNITE_PLAYLIST_VERSION,
                        subregions=ALL_SUBREGIONS,
                        join_session=not MM_CHURN,
                    )
                    gate_requeue = getattr(run, 'gate_requeue', False)
                    run.gate_requeue = False
                    if not matched and not gate_requeue:
                        break
                    if not MM_CHURN and not gate_requeue:
                        break
                    run.matched.discard(account_id)
                    run.requeues += 1
                    await self.update_status(interaction, run)
                    # With a gate, run_eos_account already waited for it; without
                    # one (solo /mm) keep the per-run delay.
                    if getattr(run, 'requeue_gate', None) is None and not gate_requeue:
                        try:
                            await asyncio.wait_for(run.stop_event.wait(),
                                                   timeout=MM_REQUEUE_DELAY)
                        except asyncio.TimeoutError:
                            pass
                return
            cycle = 0
            while not run.stop_event.is_set():
                cycle += 1
                ws: Optional[aiohttp.ClientWebSocketResponse] = None
                errored_this_cycle = False
                matched_this_cycle = False
                match_assigned_at: Optional[float] = None
                drop_now = False
                seen_states = set()

                try:
                    run.connected.discard(account_id)
                    run.queued.discard(account_id)
                    run.matched.discard(account_id)

                    token = await self.authenticate_device(account)

                    if cycle == 1 and run.ticket_barrier:
                        try:
                            await asyncio.wait_for(run.ticket_barrier.wait(), timeout=MM_SYNC_TIMEOUT)
                        except (asyncio.TimeoutError, asyncio.BrokenBarrierError):
                            pass

                    party_options = {}
                    if run.party_accounts:
                        if not run.party.intact():
                            raise PartyError('Party is no longer complete.')
                        party_options = dict(party_id=run.party_id,
                                             party_members=[a['accountId'] for a in run.party_accounts])
                    ticket = await self.get_ticket(account, token, run.playlist, run.region, run.subregion, **party_options)
                    checksum = calc_checksum(ticket["payload"], ticket["signature"])
                    mms_auth = " ".join([
                        "Epic-Signed", ticket["ticketType"],
                        ticket["payload"], ticket["signature"], checksum,
                    ])
                    service_url = ticket["serviceUrl"]
                    origin = service_url.replace("wss://", "https://").replace("ws://", "http://")
                    headers = {
                        "Authorization": mms_auth,
                        "Origin": origin,
                        "User-Agent": FORTNITE_USER_AGENT,
                    }

                    if cycle == 1 and run.ws_barrier:
                        try:
                            await asyncio.wait_for(run.ws_barrier.wait(), timeout=MM_SYNC_TIMEOUT)
                        except (asyncio.TimeoutError, asyncio.BrokenBarrierError):
                            pass

                    ws = await self.http.ws_connect(
                        service_url, headers=headers,
                        ssl=self.mm_ssl_context, proxy=FIDDLER_PROXY, heartbeat=30,
                    )
                    run.sockets[account_id] = ws
                    run.connected.add(account_id)
                    run.failed.discard(account_id)
                    await self.update_status(interaction, run)

                    while True:
                        if run.stop_event.is_set():
                            break

                        try:
                            msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
                        except asyncio.TimeoutError:
                            msg = None

                        if matched_this_cycle and match_assigned_at is not None:
                            if time.monotonic() - match_assigned_at >= MM_MATCH_TIMEOUT:
                                print(f"[MM TIMEOUT] {short_id} matched but no Play after {MM_MATCH_TIMEOUT:.0f}s — dropping and requeueing")
                                drop_now = True
                                break

                        if msg is None:
                            continue

                        if msg.type == aiohttp.WSMsgType.TEXT:
                            try:
                                message = json.loads(msg.data)
                            except json.JSONDecodeError:
                                continue
                            payload = message.get("payload") or {}
                            state = payload.get("state")
                            if state and state not in seen_states:
                                seen_states.add(state)
                                print(f"[MM WS] {short_id} state={state} "
                                      f"name={message.get('name')}")

                            if state == "Queued":
                                run.queued.add(account_id)
                                run.matched.discard(account_id)
                                await self.update_status(interaction, run)

                            if payload.get("matchId"):
                                run.queued.discard(account_id)
                                run.match_id = str(payload.get("matchId"))
                                if not run.match_started_at:
                                    run.match_started_at = time.monotonic()
                                run.matched.add(account_id)
                                run.grouping[account_id] = {
                                    "matchId": payload.get("matchId"),
                                    "sessionId": payload.get("sessionId"),
                                }
                                print(f"[MM MATCH] {short_id} "
                                      f"match={payload.get('matchId')} "
                                      f"session={payload.get('sessionId')}")
                                matched_this_cycle = True
                                match_assigned_at = time.monotonic()
                                await self.update_status(interaction, run)

                                if MM_CHURN:
                                    print(f"[MM CHURN] {short_id} matched — dropping and requeueing")
                                    drop_now = True
                                    break

                            if message.get("name") == "Play":
                                run.played.add(account_id)
                                run.assignments += 1
                                await self.update_status(interaction, run)

                                if MM_CHURN:
                                    print(f"[MM CHURN] {short_id} got Play — dropping and requeueing")
                                    drop_now = True
                                    break
                                else:
                                    match_assigned_at = None
                                    matched_this_cycle = False

                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                            if msg.type == aiohttp.WSMsgType.ERROR:
                                raise RuntimeError("Matchmaking WebSocket error") from ws.exception()
                            break

                except Exception as exc:
                    errored_this_cycle = True
                    run.failed.add(account_id)
                    if isinstance(exc, aiohttp.ClientConnectorCertificateError):
                        run.errors[account_id] = f"{short_id}: TLS certificate rejected; check FIDDLER_CA_CERT"
                        print(f"[MM TLS] {short_id}: {exc.certificate_error}")
                    else:
                        run.errors[account_id] = f"{short_id}: {type(exc).__name__}"
                    await self.update_status(interaction, run)

                finally:
                    run.sockets.pop(account_id, None)
                    run.connected.discard(account_id)
                    if ws and not ws.closed:
                        try:
                            await ws.close()
                        except Exception:
                            pass

                if run.stop_event.is_set() or not MM_PERSISTENT_POOL:
                    break

                should_requeue = MM_CHURN or errored_this_cycle or drop_now

                if not should_requeue:
                    try:
                        await asyncio.wait_for(run.stop_event.wait(), timeout=3600)
                    except asyncio.TimeoutError:
                        pass
                    continue

                run.queued.discard(account_id)
                run.matched.discard(account_id)
                run.requeues += 1
                await self.update_status(interaction, run)

                delay = MM_REQUEUE_DELAY if drop_now else MM_ERROR_RETRY_DELAY
                try:
                    await asyncio.wait_for(run.stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            if not run.party_accounts:
                await _release_account(account_id, run.run_id)

    async def stop_run(self, run: MMRun, save_history: bool = True) -> None:
        run.stop_event.set()
        for ws in list(run.sockets.values()):
            try:
                await ws.close()
            except Exception:
                pass
        for task in list(run.tasks):
            if not task.done():
                task.cancel()
        if run.tasks:
            await asyncio.gather(*run.tasks, return_exceptions=True)
        # Also covers a command stopped before its supervisor first executes.
        for account in run.party_accounts:
            await _release_account(account['accountId'], run.run_id)

        if save_history:
            ended_at = time.monotonic()
            append_history({
                "run_id": run.run_id,
                "playlist": run.playlist,
                "region": run.region,
                "subregion": run.subregion,
                "total_bots": run.total,
                "matched": len(run.matched),
                "match_id": run.match_id,
                "session_id": getattr(run, "session_id", None),
                "started_at": run.started_at,
                "ended_at": ended_at,
                "duration_s": ended_at - run.started_at,
                "requeues": run.requeues,
                "recovered": run.recovered,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            })

    # ========================================================
    # multi-ticket probe (diagnostic)
    # ========================================================
    async def run_multiticket(self, account: Dict[str, str], count: int,
                              playlist: str, region: str, wait: int,
                              watch: int = 60, poll: int = 2,
                              stagger: int = 0,
                              beat_batch: int = 0) -> Dict[str, Any]:
        """Fire `count` join tickets from ONE account (optionally staggered by
        `stagger` seconds), then keep heartbeating for `watch` seconds and log
        the exact moment any ticket flips to MATCH_ASSIGNED."""
        short = account["accountId"][:8]
        print(f"[MMTEST] {short} start count={count} playlist={playlist} "
              f"region={region} wait={wait}s watch={watch}s poll={poll}s "
              f"stagger={stagger}s beat_batch={beat_batch}")
        effective_watch = watch if watch >= 10 else 60
        if watch < 10:
            print(f"[MMTEST] {short} WARNING watch={watch}s is too short to observe "
                  f"anything; using {effective_watch}s instead. "
                  f"(Omit the watch option to use the default.)")

        identity = await authenticate_account(
            self.http, account=account, basic_token=EOS_BASIC_TOKEN,
            deployment_id=EOS_DEPLOYMENT_ID, proxy=FIDDLER_PROXY)
        print(f"[MMTEST] {short} auth ok puid={identity.product_user_id[:8]}... "
              f"expires_in={identity.expires_in}s")

        headers = {"Authorization": f"Bearer {identity.access_token}",
                   "Content-Type": "application/json"}
        if EOS_MATCHMAKING_UA:
            headers["User-Agent"] = EOS_MATCHMAKING_UA

        run = SimpleNamespace(playlist=playlist, region=region, subregion="")
        body = join_body(identity.product_user_id, run, FORTNITE_BUILD_ID,
                         FORTNITE_PLAYLIST_VERSION, ALL_SUBREGIONS,
                         overrides=load_profile())
        print(f"[MMTEST] {short} body={body}")
        base = (f"https://api.epicgames.dev/epic/matchmaking/v2/"
                f"{EOS_DEPLOYMENT_ID}/ticket")

        accepted: List[str] = []
        rejected: List[str] = []

        async def fire(index: int):
            ticket_id = secrets.token_hex(16)
            try:
                payload = await _request(
                    self, "POST", f"{base}/join?ticketId={ticket_id}",
                    headers=headers, data=body, proxy=FIDDLER_PROXY)
                accepted.append(ticket_id)
                print(f"[MMTEST] {short} #{index:02d} join 200 "
                      f"ticket={ticket_id} resp={json.dumps(payload)[:160]}")
            except EOSHTTPError as exc:
                rejected.append(f"{exc.status} {exc.error_code or ''}".strip())
                print(f"[MMTEST] {short} #{index:02d} join {exc.status} "
                      f"ticket={ticket_id} code={exc.error_code} "
                      f"msg={str(exc.error_message)[:120]} corr={exc.correlation_id}")
            except Exception as exc:
                rejected.append(type(exc).__name__)
                print(f"[MMTEST] {short} #{index:02d} join EXC "
                      f"{type(exc).__name__}: {exc}")

        if stagger > 0:
            print(f"[MMTEST] {short} firing {count} joins, {stagger}s apart...")
            for i in range(count):
                await fire(i)
                if i < count - 1:
                    await asyncio.sleep(stagger)
        else:
            await asyncio.gather(*[fire(i) for i in range(count)])
        print(f"[MMTEST] {short} joins done accepted={len(accepted)} "
              f"rejected={len(rejected)}")

        async def beat(ticket_id: str):
            try:
                result = await _request(
                    self, "PUT", f"{base}/{ticket_id}/heartbeat",
                    headers=headers, data=None, proxy=FIDDLER_PROXY)
                if isinstance(result, dict):
                    return ticket_id, result.get("ticketState"), result, None
                return ticket_id, "?", result, None
            except EOSHTTPError as exc:
                return (ticket_id,
                        f"{exc.status} {exc.error_code or ''}".strip(),
                        None, exc)
            except Exception as exc:
                return ticket_id, type(exc).__name__, None, exc

        states: Dict[str, str] = {}
        assigned: Dict[str, Dict[str, Any]] = {}
        pending = set(accepted)
        started = time.monotonic()

        def process(ticket_id: str, state: str, payload, err):
            prev = states.get(ticket_id)
            states[ticket_id] = state
            if err is not None:
                if isinstance(err, EOSHTTPError):
                    print(f"[MMTEST] {short} ticket={ticket_id} heartbeat "
                          f"{err.status} code={err.error_code} "
                          f"msg={str(err.error_message)[:100]} corr={err.correlation_id}")
                    if err.status in (404, 410):
                        pending.discard(ticket_id)
                else:
                    print(f"[MMTEST] {short} ticket={ticket_id} heartbeat EXC "
                          f"{type(err).__name__}: {err}")
                return
            if state == "MATCH_ASSIGNED" and prev != "MATCH_ASSIGNED":
                pending.discard(ticket_id)
                detail = (payload.get("terminalStateDetail")
                          if isinstance(payload, dict) else None)
                decoded = (_decode_jwt_payload(detail.get("payload"))
                           if isinstance(detail, dict) else None)
                session_id = _extract_session_id(decoded)
                match_id = None
                if isinstance(decoded, dict):
                    match = decoded.get("match")
                    if isinstance(match, dict):
                        match_id = match.get("matchId")
                assigned[ticket_id] = {"session": session_id, "match": match_id}
                elapsed = time.monotonic() - started
                print(f"[MMTEST] {short} *** MATCH ASSIGNED *** "
                      f"{datetime.now(timezone.utc).isoformat()} "
                      f"ticket={ticket_id} session={session_id} "
                      f"match={match_id} (+{elapsed:.1f}s)")
            elif state in ("MATCHMAKING", None):
                if prev != state:
                    print(f"[MMTEST] {short} ticket={ticket_id} state={state} "
                          f"payload={json.dumps(payload)[:200]}")
            else:
                pending.discard(ticket_id)
                print(f"[MMTEST] {short} ticket={ticket_id} state={state} "
                      f"payload={json.dumps(payload)[:300]}")

        if pending and wait > 0:
            print(f"[MMTEST] {short} waiting {wait}s before monitoring...")
            await asyncio.sleep(wait)

        if pending:
            monitor_started = time.monotonic()
            end = monitor_started + max(0, effective_watch)
            hb_queue = deque(accepted)
            pass_no = 0
            status_every = max(1, (15 + max(1, poll) - 1) // max(1, poll))
            while pending:
                pass_no += 1
                if beat_batch > 0:
                    window = []
                    while hb_queue and len(window) < beat_batch:
                        ticket_id = hb_queue.popleft()
                        if ticket_id in pending:
                            window.append(ticket_id)
                            hb_queue.append(ticket_id)
                else:
                    window = list(pending)
                results = await asyncio.gather(*[beat(t) for t in window])
                for ticket_id, state, payload, err in results:
                    process(ticket_id, state, payload, err)
                if pass_no == 1:
                    sample = next((r for r in results if r[2]), None)
                    if sample:
                        print(f"[MMTEST] {short} sample heartbeat payload="
                              f"{json.dumps(sample[2])[:400]}")
                if pass_no % status_every == 0:
                    counts: Dict[str, int] = {}
                    for s in states.values():
                        counts[s] = counts.get(s, 0) + 1
                    print(f"[MMTEST] {short} poll#{pass_no} pending={len(pending)} "
                          f"states={counts}")
                if not pending or time.monotonic() >= end:
                    break
                await asyncio.sleep(max(1, poll))
            print(f"[MMTEST] {short} monitoring ended — passes={pass_no} "
                  f"elapsed={time.monotonic() - monitor_started:.1f}s "
                  f"(watch={effective_watch}s). If passes is tiny, watch was too small.")

        live = sum(1 for s in states.values()
                   if s in ("MATCHMAKING", "MATCH_ASSIGNED"))
        sessions = sorted({v["session"] for v in assigned.values() if v["session"]})
        print(f"[MMTEST] {short} summary accepted={len(accepted)} "
              f"rejected={len(rejected)} live={live}/{len(accepted)} "
              f"assigned={len(assigned)} sessions={sessions}")

        for ticket_id in accepted:
            try:
                await _request(
                    self, "DELETE", f"{base}/{ticket_id}/close",
                    headers=headers, data=None, proxy=FIDDLER_PROXY,
                    allow_read_empty=True, ok_statuses=(200, 204, 404))
            except Exception:
                pass
        print(f"[MMTEST] {short} closed {len(accepted)} ticket(s)")

        return {
            "accepted": len(accepted),
            "rejected": len(rejected),
            "reject_reasons": rejected[:10],
            "live": live,
            "assigned": len(assigned),
            "sessions": sessions,
            "states": list(states.values())[:10],
        }

    # ========================================================
    # /mmparty
    # ========================================================
    async def refresh_party_rank(self, interaction, run):
        while not run.stop_event.is_set():
            run.rank_display = await lookup_party_rank(
                self.http, run.party.clients, run.playlist, proxy=FIDDLER_PROXY)
            await self.update_status(interaction, run)
            try:
                await asyncio.wait_for(run.stop_event.wait(), timeout=300)
            except asyncio.TimeoutError:
                pass

    async def run_party(self, interaction, run):
        children = []
        rank_task = None
        eos_layer = MM_PARTY_LAYER == "eos"
        try:
            if eos_layer:
                # EOS party layer: no fortnitepy/XMPP party. The roster is
                # expressed purely as EOS tickets (shared SocialPartyId +
                # partyMembers, every member join/heartbeats one shared ticket,
                # handled inside run_eos_account).
                if run.stop_event.is_set():
                    return
                run.transport = 'eos'
                # One shared SocialPartyId for the whole roster, generated here
                # because there is no fortnitepy party to supply it.
                run.party_id = secrets.token_hex(16)
                run.party_state = 'queued as one EOS party'
                run.rank_display = {
                    'label': 'Unknown', 'members': {}, 'checked': None,
                    'note': 'EOS party layer: no party clients to look up.'}
                await self.update_status(interaction, run)
            else:
                last_exc = None
                for attempt in range(PARTY_OPEN_ATTEMPTS):
                    try:
                        run.party = FortniteParty(run.party_accounts)
                        run.party_id = await asyncio.wait_for(
                            run.party.open(run.playlist, run.region), timeout=120)
                        last_exc = None
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        last_exc = exc
                        try:
                            await run.party.close()
                        except Exception:
                            pass
                        run.party = None
                        if attempt < PARTY_OPEN_ATTEMPTS - 1:
                            print(f'[MM PARTY RETRY] {run.run_id}: forming party failed '
                                  f'({type(exc).__name__}); retry '
                                  f'{attempt + 1}/{PARTY_OPEN_ATTEMPTS - 1}')
                            await asyncio.sleep(PARTY_OPEN_RETRY_DELAY + attempt)
                if last_exc is not None:
                    raise last_exc
                if run.stop_event.is_set():
                    return
                rank_task = asyncio.create_task(self.refresh_party_rank(interaction, run))
                run.party_state = 'queued as one party'
                run.transport = MM_PARTY_TRANSPORT
                start_mm = getattr(run.party, 'start_matchmaking', None)
                if start_mm is not None:
                    try:
                        await start_mm(run.playlist, run.region, FORTNITE_BUILD_ID,
                                       FORTNITE_PLAYLIST_VERSION)
                    except Exception as exc:
                        print(f'[MM PARTY MM-START] {run.run_id}: '
                              f'{type(exc).__name__}: {exc}')
                try:
                    print(f'[MM PARTY META] {run.run_id}: '
                          f'{run.party.matchmaking_state()}')
                except Exception:
                    pass
                await self.update_status(interaction, run)
            # Legacy: every member owns a ticket + WebSocket, all sharing the
            # party id and full partyPlayerIds roster. EOS: one coordinator
            # worker (run_eos_account fans the tickets out itself).
            if run.transport == 'legacy':
                workers = [asyncio.create_task(self.run_account(interaction, run, account))
                           for account in run.party_accounts]
            else:
                workers = [asyncio.create_task(
                    self.run_account(interaction, run, run.party_accounts[0]))]
            run.tasks.extend(workers)
            if eos_layer:
                # No fortnitepy monitor: the run ends when a worker stops or
                # the stop event fires.
                monitor = asyncio.create_task(run.stop_event.wait())
            else:
                monitor = asyncio.create_task(run.party.monitor())
            stopped = asyncio.create_task(run.stop_event.wait())
            children = workers + [monitor, stopped]
            done, _ = await asyncio.wait(children, return_when=asyncio.FIRST_COMPLETED)
            if monitor in done:
                await monitor
            for worker in workers:
                if worker in done:
                    await worker
            if any(worker in done for worker in workers):
                if run.failed:
                    run.party_state = 'queue failed'
                    return
                run.party_state = 'holding party'
                await self.update_status(interaction, run)
                done, _ = await asyncio.wait([monitor, stopped], return_when=asyncio.FIRST_COMPLETED)
                if monitor in done:
                    await monitor
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            run.party_state = 'failed'
            leader = run.party_accounts[0]['accountId']
            run.failed.add(leader)
            # Library errors can contain request bodies and credentials.
            run.errors[leader] = (str(exc) if isinstance(exc, PartyError) else
                                  describe_failure(exc, getattr(run.party, 'stage', 'party setup')))
            print(f'[MM PARTY ERROR] {run.run_id}: {run.errors[leader]}')
        finally:
            run.stop_event.set()
            if rank_task is not None:
                children.append(rank_task)
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            if run.party is not None:
                await run.party.close()
            for account in run.party_accounts:
                await _release_account(account['accountId'], run.run_id)
            if run.party_state not in {'failed', 'queue failed'}:
                run.party_state = 'stopped'
            await self.update_status(interaction, run)

    @app_commands.command(name='mmparty', description='Choose one leader and three bots to form and queue a party')
    @app_commands.describe(
        leader='Choose your Platinum+ account (rank is not checked by the bot)',
        member1='First unranked bot', member2='Second unranked bot', member3='Third unranked bot',
        playlistid='Four-player playlist ID, e.g. your ranked Squads playlist',
        region='Matchmaking region', subregion='Subregion (default: ALL)',
    )
    @app_commands.choices(region=REGION_CHOICES, subregion=SUBREGION_CHOICES)
    async def mmparty(self, interaction: discord.Interaction, leader: str,
                      member1: str, member2: str, member3: str, playlistid: str,
                      region: Optional[app_commands.Choice[str]] = None,
                      subregion: Optional[app_commands.Choice[str]] = None):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message('❌ Not allowed.', ephemeral=False)
        await interaction.response.defer(ephemeral=False)
        try:
            selected = resolve_members(load_accounts(), [leader, member1, member2, member3])
            playlist = playlistid.strip().lower()
            if not playlist.startswith('playlist_') or 'squad' not in playlist:
                raise PartyError('Select a Squads playlist for this four-account party.')
            if MAX_MM_BOTS < 4:
                raise PartyError('MAX_MM_BOTS must allow at least four accounts.')
            load_party_library()
            selected_region = region.value if region else DEFAULT_REGION
            selected_subregion = subregion.value if subregion else DEFAULT_SUBREGION
            run_id = make_run_id(selected_region, selected_subregion)
            async with _claims_lock():
                if any(a['accountId'] in _ACCOUNT_CLAIMS for a in selected):
                    raise PartyError('One of those accounts is already in use. Choose another or /mmstop its run.')
                for account in selected:
                    _ACCOUNT_CLAIMS[account['accountId']] = run_id
        except PartyError as exc:
            return await interaction.edit_original_response(content=f'❌ {exc}')

        run = MMRun(run_id, 4, playlist, selected_region, selected_subregion,
                    party_accounts=selected)
        self.active_runs.setdefault(interaction.user.id, {})[run_id] = run
        try:
            await interaction.edit_original_response(
                content=f'Forming party **{run_id}**. Stop with `/mmstop run_id:{run_id}`.',
                embed=self.build_embed(run))
            run.tasks.append(asyncio.create_task(self.run_party(interaction, run)))
        except BaseException:
            self.active_runs[interaction.user.id].pop(run_id, None)
            for account in selected:
                await _release_account(account['accountId'], run_id)
            raise

    @mmparty.autocomplete('leader')
    @mmparty.autocomplete('member1')
    @mmparty.autocomplete('member2')
    @mmparty.autocomplete('member3')
    async def party_account_choices(self, interaction: discord.Interaction, current: str):
        if not self.allowed(interaction.user.id):
            return []
        chosen = {getattr(interaction.namespace, key, None)
                  for key in ('leader', 'member1', 'member2', 'member3')}
        choices = []
        seen = set()
        for account in load_accounts():
            account_id = account['accountId']
            name = account.get('accountName') or account_id[:8]
            if account_id in seen or account_id in chosen or account_id in _ACCOUNT_CLAIMS:
                continue
            if current.casefold() not in name.casefold() and current.casefold() not in account_id.casefold():
                continue
            seen.add(account_id)
            choices.append(app_commands.Choice(name=f'{name} ({account_id[:8]})'[:100], value=account_id))
        return choices[:25]

    # ========================================================
    # Shared: queue several 4-account parties at once
    # ========================================================
    async def _queue_parties(self, interaction, groups, playlistid,
                             region_value, subregion_value):
        playlist = (playlistid or DEFAULT_PLAYLIST).strip().lower()
        if not playlist.startswith('playlist_') or 'squad' not in playlist:
            raise PartyError('Select a Squads playlist for these four-account parties.')
        if MAX_MM_BOTS < 4:
            raise PartyError('MAX_MM_BOTS must allow at least four accounts.')
        load_party_library()
        selected_region = region_value or DEFAULT_REGION
        selected_subregion = subregion_value or DEFAULT_SUBREGION
        flat = [a for group in groups for a in group]
        if len({a['accountId'] for a in flat}) != len(flat):
            raise PartyError('An account was listed in more than one party.')
        existing = set(self.active_runs.get(interaction.user.id, {}))
        run_ids = []
        async with _claims_lock():
            if any(a['accountId'] in _ACCOUNT_CLAIMS for a in flat):
                raise PartyError('One of those accounts is already in use. '
                                 'Choose another or /mmstop its run.')
            for _ in groups:
                rid = make_run_id(selected_region, selected_subregion)
                while rid in run_ids or rid in existing:
                    rid = make_run_id(selected_region, selected_subregion)
                run_ids.append(rid)
            for rid, group in zip(run_ids, groups):
                for account in group:
                    _ACCOUNT_CLAIMS[account['accountId']] = rid
        user_runs = self.active_runs.setdefault(interaction.user.id, {})
        runs = []
        # One barrier across every party so all tickets go live together; the
        # matchmaker then sees the whole pool at once instead of seating the
        # first parties before the last ones have joined.
        barrier = asyncio.Barrier(len(groups)) if len(groups) > 1 else None
        hb_barrier = asyncio.Barrier(len(groups)) if len(groups) > 1 else None
        # Shared requeue gate: when ANY party gets a match, ALL parties requeue
        # MM_REQUEUE_DELAY later (generation counter so each cycle is distinct).
        requeue_gate = {'gen': 0, 'event': None}
        # Shared refresh gate: all parties rotate their ticket on the same beat.
        refresh_gate = {'gen': 0, 'event': None}
        # One queue-start timestamp for the whole pool (all ages read the same).
        pool_clock = {'started_at': None}
        for rid, group in zip(run_ids, groups):
            run = MMRun(rid, 4, playlist, selected_region, selected_subregion,
                        party_accounts=group)
            run.ticket_barrier = barrier
            run.ws_barrier = hb_barrier
            run.requeue_gate = requeue_gate
            run.refresh_gate = refresh_gate
            run.pool_clock = pool_clock
            user_runs[rid] = run
            runs.append(run)
        try:
            await interaction.edit_original_response(
                content=f'Forming **{len(runs)}** parties: '
                        + ', '.join(f'`{r.run_id}`' for r in runs))
            for run in runs:
                run.tasks.append(asyncio.create_task(self.run_party(interaction, run)))
        except BaseException:
            for run in runs:
                user_runs.pop(run.run_id, None)
                for account in run.party_accounts:
                    await _release_account(account['accountId'], run.run_id)
            raise
        return runs

    # ========================================================
    # /mmparties  — queue several 4-account parties at once
    # ========================================================
    @app_commands.command(name='mmparties',
                          description='Queue several 4-account parties in one command')
    @app_commands.describe(
        members='Account IDs or names, 4 per party, separated by spaces/commas/newlines',
        playlistid='Four-player Squads playlist ID',
        region='Matchmaking region', subregion='Subregion (default: ALL)',
    )
    @app_commands.choices(region=REGION_CHOICES, subregion=SUBREGION_CHOICES)
    async def mmparties(self, interaction: discord.Interaction, members: str,
                        playlistid: str,
                        region: Optional[app_commands.Choice[str]] = None,
                        subregion: Optional[app_commands.Choice[str]] = None):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message('❌ Not allowed.', ephemeral=False)
        await interaction.response.defer(ephemeral=False)
        try:
            tokens = [t for t in members.replace(',', ' ').split() if t]
            if len(tokens) < 4 or len(tokens) % 4 != 0:
                raise PartyError(
                    'Provide account IDs/names in groups of 4 (4 × number of parties).')
            accounts = load_accounts()
            groups = [resolve_members(accounts, tokens[i:i + 4])
                      for i in range(0, len(tokens), 4)]
            await self._queue_parties(interaction, groups, playlistid,
                                      region.value if region else None,
                                      subregion.value if subregion else None)
        except PartyError as exc:
            return await interaction.edit_original_response(content=f'❌ {exc}')

    # ========================================================
    # /runall  — queue every party saved in parties.json
    # ========================================================
    @app_commands.command(name='runall',
                          description='Queue every party saved in parties.json')
    @app_commands.describe(playlistid='Override the playlist in parties.json',
                           region='Override the region in parties.json',
                           subregion='Subregion (default: ALL)')
    @app_commands.choices(region=REGION_CHOICES, subregion=SUBREGION_CHOICES)
    async def runall(self, interaction: discord.Interaction,
                     playlistid: Optional[str] = None,
                     region: Optional[app_commands.Choice[str]] = None,
                     subregion: Optional[app_commands.Choice[str]] = None):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message('❌ Not allowed.', ephemeral=False)
        await interaction.response.defer(ephemeral=False)
        try:
            groups, preset_playlist, preset_region = load_party_presets()
            await self._queue_parties(
                interaction, groups,
                playlistid or preset_playlist,
                region.value if region else preset_region,
                subregion.value if subregion else None)
        except PartyError as exc:
            return await interaction.edit_original_response(content=f'❌ {exc}')

    # ========================================================
    # /mm
    # ========================================================
    @app_commands.command(name="mm", description="🌌 Start MM — churn mode: queue, match, requeue")
    @app_commands.describe(
        playlistid="Playlist ID e.g. playlist_nobuildsolo",
        count="Number of bots to queue. Leave empty = all available",
        region="Region",
        subregion="Subregion (leave empty for ALL)",
    )
    @app_commands.choices(region=REGION_CHOICES)
    @app_commands.choices(subregion=SUBREGION_CHOICES)
    async def mm(
        self,
        interaction: discord.Interaction,
        playlistid: Optional[str] = None,
        count: Optional[app_commands.Range[int, 1, 100]] = None,
        region: Optional[app_commands.Choice[str]] = None,
        subregion: Optional[app_commands.Choice[str]] = None,
    ):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message("❌ Not allowed.", ephemeral=False)
        await interaction.response.defer(ephemeral=False)

        selected_region = region.value if region else DEFAULT_REGION
        selected_subregion = subregion.value if subregion else DEFAULT_SUBREGION
        run_id = make_run_id(selected_region, selected_subregion)

        if interaction.user.id not in self.active_runs:
            self.active_runs[interaction.user.id] = {}

        user_runs = self.active_runs[interaction.user.id]

        accounts = load_accounts()
        if not accounts:
            return await interaction.edit_original_response(content="❌ No accounts in accounts.json")

        available = [a for a in accounts if not _is_claimed_by_other(a["accountId"], run_id)]
        max_available = min(len(available), MAX_MM_BOTS)

        if count is not None:
            if count > max_available:
                return await interaction.edit_original_response(
                    content=f"❌ You requested {count} bots but only **{max_available}** available (unclaimed)."
                )
            bots = count
        else:
            bots = max_available

        if bots < 1:
            return await interaction.edit_original_response(
                content="❌ No unclaimed accounts available. Stop an active run first with `/mmstop`."
            )

        playlist = (playlistid or DEFAULT_PLAYLIST).strip().lower()

        run = MMRun(
            run_id=run_id,
            total=bots,
            playlist=playlist,
            region=selected_region,
            subregion=selected_subregion,
        )
        run.ticket_barrier = asyncio.Barrier(bots)
        run.ws_barrier = asyncio.Barrier(bots)
        user_runs[run_id] = run

        mode = "EOS churn" if MM_TRANSPORT == "eos" else ("churn" if MM_CHURN else "hold")
        await interaction.edit_original_response(
            content=f"🌌 Started run: **{run_id}** ({mode} mode)\nPlaylist: `{playlist}`\nBots: **{bots}**",
            embed=self.build_embed(run)
        )

        for account in available[:bots]:
            task = asyncio.create_task(self.run_account(interaction, run, account))
            run.tasks.append(task)

    # ========================================================
    # /mmclone
    # ========================================================
    @app_commands.command(name="mmclone", description="🔄 Clone an active run to a new region/subregion")
    @app_commands.describe(
        source_run_id="Source run ID",
        new_region="New region",
        new_subregion="New subregion (leave empty for ALL)",
        new_count="Override bot count",
    )
    @app_commands.choices(new_region=REGION_CHOICES)
    @app_commands.choices(new_subregion=SUBREGION_CHOICES)
    async def mmclone(
        self,
        interaction: discord.Interaction,
        source_run_id: str,
        new_region: app_commands.Choice[str],
        new_subregion: Optional[app_commands.Choice[str]] = None,
        new_count: Optional[app_commands.Range[int, 1, 100]] = None,
    ):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message("❌ Not allowed.", ephemeral=False)
        await interaction.response.defer(ephemeral=False)

        if interaction.user.id not in self.active_runs or source_run_id not in self.active_runs[interaction.user.id]:
            return await interaction.edit_original_response(content=f"❌ Source run `{source_run_id}` not found.")

        source = self.active_runs[interaction.user.id][source_run_id]
        if source.party_accounts:
            return await interaction.edit_original_response(
                content='Use `/mmparty` to choose four available accounts for a new party.')
        selected_subregion = new_subregion.value if new_subregion else DEFAULT_SUBREGION
        run_id = make_run_id(new_region.value, selected_subregion)

        accounts = load_accounts()
        if not accounts:
            return await interaction.edit_original_response(content="❌ No accounts in accounts.json")

        available = [a for a in accounts if not _is_claimed_by_other(a["accountId"], run_id)]
        max_available = min(len(available), MAX_MM_BOTS)
        bots = new_count if new_count is not None else source.total
        bots = min(bots, max_available)

        if bots < 1:
            return await interaction.edit_original_response(
                content="❌ No unclaimed accounts available. Stop an active run first with `/mmstop`."
            )

        run = MMRun(
            run_id=run_id,
            total=bots,
            playlist=source.playlist,
            region=new_region.value,
            subregion=selected_subregion,
        )
        run.ticket_barrier = asyncio.Barrier(bots)
        run.ws_barrier = asyncio.Barrier(bots)
        self.active_runs[interaction.user.id][run_id] = run

        await interaction.edit_original_response(
            content=f"🔄 Cloned `{source_run_id}` → **{run_id}**\nPlaylist: `{run.playlist}` | Bots: **{bots}**",
            embed=self.build_embed(run)
        )

        for account in available[:bots]:
            task = asyncio.create_task(self.run_account(interaction, run, account))
            run.tasks.append(task)

    # ========================================================
    # /mmstop
    # ========================================================
    @app_commands.command(name="mmstop", description="🛑 Stop a specific MM run")
    @app_commands.describe(run_id="Run ID — leave empty to list all")
    async def mmstop(self, interaction: discord.Interaction, run_id: Optional[str] = None):
        if interaction.user.id not in self.active_runs or not self.active_runs[interaction.user.id]:
            return await interaction.response.send_message("❌ No active runs.", ephemeral=False)

        user_runs = self.active_runs[interaction.user.id]

        if not run_id:
            return await interaction.response.send_message(
                f"📋 Active runs:\n" + "\n".join(f"• `{rid}`" for rid in user_runs.keys()) +
                "\n\nStop one with: `/mmstop run_id:...`",
                ephemeral=False
            )

        if run_id not in user_runs:
            return await interaction.response.send_message(
                f"❌ Run `{run_id}` not found.\nActive: {', '.join(f'`{r}`' for r in user_runs.keys())}",
                ephemeral=False
            )

        await interaction.response.defer(ephemeral=False)
        run = user_runs.pop(run_id)
        await self.stop_run(run, save_history=True)
        await interaction.edit_original_response(content=f"✅ Stopped run: **{run_id}**")

    # ========================================================
    # /mmstatus
    # ========================================================
    @app_commands.command(name="mmstatus", description="🌌 Dashboard — see ALL active runs")
    async def mmstatus(self, interaction: discord.Interaction):
        if interaction.user.id not in self.active_runs or not self.active_runs[interaction.user.id]:
            return await interaction.response.send_message("No active runs.", ephemeral=False)

        user_runs = self.active_runs[interaction.user.id]
        total_bots = sum(r.total for r in user_runs.values())
        total_connected = sum(len(r.connected) for r in user_runs.values())
        total_queued = sum(len(r.queued) for r in user_runs.values())
        total_matched = sum(len(r.matched) for r in user_runs.values())

        header = f"🌌 **{len(user_runs)} Active Run(s)** | Connected: {total_connected}/{total_bots} | Queued: {total_queued} | Matched: {total_matched}"
        embeds = [self.build_embed(run) for run in user_runs.values()]

        await interaction.response.send_message(header, embeds=embeds[:10], ephemeral=False)

    # ========================================================
    # /mmhistory
    # ========================================================
    @app_commands.command(name="mmhistory", description="📈 View recent match history")
    async def mmhistory(self, interaction: discord.Interaction):
        history = load_history()
        if not history:
            return await interaction.response.send_message("📈 No history yet.", ephemeral=False)

        lines = []
        for entry in history[-15:][::-1]:
            dur = f"{entry['duration_s']:.1f}s"
            matched = "✅" if entry["matched"] > 0 else "❌"
            lines.append(
                f"{matched} `{entry['run_id']}` | {entry['playlist']} | "
                f"{entry['total_bots']} bots | {dur} | {entry['timestamp_utc'][:19]}"
            )

        await interaction.response.send_message(
            "📈 **Recent Match History**\n" + "\n".join(lines),
            ephemeral=False
        )

    # ========================================================
    # /mmaccounts
    # ========================================================
    @app_commands.command(name="mmaccounts", description="🤖 Show loaded accounts")
    async def mmaccounts(self, interaction: discord.Interaction):
        accounts = load_accounts()
        await interaction.response.send_message(
            f"🤖 Accounts loaded: **{len(accounts)}** | Max allowed: **{MAX_MM_BOTS}**", ephemeral=True
        )


    # ========================================================
    # /mmmultiticket (diagnostic)
    # ========================================================
    @app_commands.command(
        name="mmmultiticket",
        description="🧪 Fire N tickets from ONE account to test for duplicate queue entries")
    @app_commands.describe(
        count="How many join tickets to fire from the single account",
        account="accountId or account-name prefix (leave empty for first account)",
        playlistid="Playlist ID (leave empty for default)",
        region="Region",
        wait="Seconds to wait before monitoring starts (0 = start immediately)",
        watch="Seconds to keep heartbeating and watch for MATCH_ASSIGNED",
        poll="Seconds between heartbeats while watching",
        stagger="Seconds to wait between firing each join ticket (0 = all at once)",
        beat_batch="Max tickets to heartbeat per pass (0 = all at once)",
    )
    @app_commands.choices(region=REGION_CHOICES)
    async def mmmultiticket(
        self,
        interaction: discord.Interaction,
        count: app_commands.Range[int, 1, 50] = 20,
        account: Optional[str] = None,
        playlistid: Optional[str] = None,
        region: Optional[app_commands.Choice[str]] = None,
        wait: app_commands.Range[int, 0, 120] = 0,
        watch: app_commands.Range[int, 0, 600] = 60,
        poll: app_commands.Range[int, 1, 30] = 2,
        stagger: app_commands.Range[int, 0, 15] = 0,
        beat_batch: app_commands.Range[int, 0, 50] = 0,
    ):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message("❌ Not allowed.", ephemeral=False)
        if MM_TRANSPORT != "eos":
            return await interaction.response.send_message(
                "❌ Multi-ticket test is EOS-only (set MM_TRANSPORT=eos).", ephemeral=False)
        await interaction.response.defer(ephemeral=False)

        accounts = load_accounts()
        if not accounts:
            return await interaction.edit_original_response(content="❌ No accounts in accounts.json")

        if account:
            account = account.strip()
            selected = next(
                (a for a in accounts
                 if a["accountId"] == account
                 or a.get("accountName", "").lower().startswith(account.lower())),
                None)
            if not selected:
                return await interaction.edit_original_response(
                    content=f"❌ No account matching `{account}`.")
        else:
            selected = accounts[0]

        playlist = (playlistid or DEFAULT_PLAYLIST).strip().lower()
        selected_region = region.value if region else DEFAULT_REGION
        short = selected["accountId"][:8]

        await interaction.edit_original_response(
            content=f"🧪 Firing **{count}** tickets from ONE account `{short}` "
                    f"on `{playlist}` / `{selected_region}` (stagger {stagger}s, "
                    f"beat_batch {beat_batch}) — watching {watch}s...")

        try:
            result = await self.run_multiticket(
                selected, count, playlist, selected_region, wait, watch, poll,
                stagger, beat_batch)
        except Exception as exc:
            return await interaction.edit_original_response(
                content=f"❌ Test failed: {type(exc).__name__}: {str(exc)[:200]}")

        embed = discord.Embed(title=f"🧪 Multi-ticket test — {short}",
                              color=get_galaxy_color("queued"))
        embed.add_field(name="Tickets fired", value=f"`{count}`", inline=True)
        embed.add_field(name="Accepted", value=f"`{result['accepted']}`", inline=True)
        embed.add_field(name="Rejected", value=f"`{result['rejected']}`", inline=True)
        embed.add_field(name="Assigned", value=f"`{result['assigned']}`", inline=True)
        if result["accepted"]:
            embed.add_field(name=f"Still queued after {watch}s",
                            value=f"`{result['live']} / {result['accepted']}`",
                            inline=True)
        if result["sessions"]:
            embed.add_field(name="Distinct sessions",
                            value="`" + "`, `".join(result["sessions"][:5]) + "`",
                            inline=False)
        if result["reject_reasons"]:
            embed.add_field(name="Reject reasons",
                            value="`" + "`, `".join(result["reject_reasons"]) + "`",
                            inline=False)
        if result["states"]:
            embed.add_field(name="Final states",
                            value="`" + "`, `".join(result["states"]) + "`",
                            inline=False)
        await interaction.edit_original_response(content=None, embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(LobbyBot(bot))
