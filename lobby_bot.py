import asyncio
import base64
import hashlib
import json
import os
import re
import ssl
import secrets
import traceback
import time
from html.parser import HTMLParser
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlencode

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from mm_ui import render_dashboard
from eos_auth import authenticate_account
from xbl_auth import xbl_refresh_to_eos, load_xbl_refresh, list_xbl_accounts, XblError

# ============================================================
# PYTHON FORTNITE MATCHMAKING UTILITY
# v2 EOS Matchmaking — heartbeat-based, JWT-decoded match info
# ============================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(dotenv_path=os.path.join(BASE_DIR, ".env"))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
LEGACY_DEVICE_AUTH_FILE = os.path.join(BASE_DIR, "lobby_device_auth.json")

FORTNITE_BASIC_TOKEN = (
    "M2Y2OWU1NmM3NjQ5NDkyYzhjYzI5ZjFhZjA4YThhMTI6"
    "YjUxZWU5Y2IxMjIzNGY1MGE2OWVmYTY3ZWY1MzgxMmU="
)

ACCOUNT_OAUTH_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/oauth/token"
MM_BASE = "https://mcp-gc.live.fngw.ol.epicgames.com"

MM_V2_BASE = "https://api.epicgames.dev/epic/matchmaking/v2"
MM_DEPLOYMENT_ID = "62a9473a2dca46b29ccf17577fcf42d7"

PARTY_API_BASE = "https://api.epicgames.dev/epic/party/v2"
PARTY_INTERNAL_BASE = "https://api.epicgames.dev/epic/party/internal/v2"

LEGACY_PLAYLIST_PREFIXES = ("playlist_habanero", "playlist_respawn")

FORTNITE_BUILD_ID = os.getenv("FORTNITE_BUILD_ID", "60969177").strip() or "60969177"
FORTNITE_PLAYLIST_VERSION = os.getenv("FORTNITE_PLAYLIST_VERSION", "2").strip() or "2"
FORTNITE_USER_AGENT = os.getenv(
    "FORTNITE_USER_AGENT",
    "Fortnite/++Fortnite+Release-44.10-CL-61568780 Windows/10.0.26100.10068.64bit",
).strip()

DEFAULT_PLAYLIST = os.getenv("DEFAULT_PLAYLIST", "playlist_nobuildbr_solo").strip() or "playlist_nobuildbr_solo"
DEFAULT_REGION = os.getenv("DEFAULT_REGION", "EU").strip().upper() or "EU"
MAX_MM_BOTS = max(1, min(int(os.getenv("MAX_MM_BOTS", "100")), 100))
MM_PERSISTENT_POOL = os.getenv("MM_PERSISTENT_POOL", "true").strip().lower() not in {"0", "false", "no", "off"}
MM_REQUEUE_DELAY = max(2.0, float(os.getenv("MM_REQUEUE_DELAY", "5")))
MM_SYNC_TIMEOUT = max(1.0, float(os.getenv("MM_SYNC_TIMEOUT", "20")))
MM_ERROR_RETRY_DELAY = max(3.0, float(os.getenv("MM_ERROR_RETRY_DELAY", "8")))
MAX_RUNS_PER_USER = max(1, min(int(os.getenv("MAX_RUNS_PER_USER", "10")), 10))
# ------------------------------------------------------------------
# Crossplay profiles. These attributes are pool separators: a ticket only
# seats with tickets carrying the same PlatformGroup, so the profile is
# chosen per run (/mm crossplay:) instead of per process.
#
# Provenance of every value below:
#   PlatformGroup "XBX"  [probe_platform.py 2026-12-17 | build 60969177 |
#                         Windows/XBX -> MATCH_ASSIGNED 1681ms,
#                         matchId=051d3f91-3b92-4ca8-95e2-84e0a0d48add |
#                         confirmed live]
#   PlatformGroup "All"  [probe_platform.py 2026-12-17 | Windows/All ->
#                         MATCH_ASSIGNED 2654ms | confirmed live]
#   Platform "Windows"   [probe_platform.py 2026-12-17 | the only Platform token
#                         the ticket endpoint accepted; XBX, XSX, XSS and
#                         XboxOne all returned HTTP 400
#                         matchmaking_service_error.game_service_b* |
#                         confirmed live]
#   InputType "KBM"      [probe_platform.py 2026-12-17 | the InputType the
#                         matching tickets carried | confirmed live]
#   legacy party./input./platform keys  [captured "party.WIN" / "input.KBM" /
#                         "player.platform=Windows" | confirmed capture. Only
#                         groupId moves per profile — it is the one attribute
#                         the probe shows separating pools.]
# CONFIRMED against a real crossplay-off client capture (ticket
# eb2daa944b14eed4c16e149d2f6c3945, build 60969177, 2026-12-17): the real
# client sends EXACTLY Platform="Windows" + PlatformGroup="XBX" + InputType=
# "KBM" and NO crossplay attribute. There is no "XboxOne" platform, no
# party.XSX, no crossplayOptOut on the v2 path. The "msft" profile already
# matches it byte for byte.
#   The difference that makes the real client land in Xbox pools is NOT in the
#   ticket -- it is in the EOS Connect token. The real token's account claim is
#   {"eat":"xbl","eaenv":"XBL_RETAIL","plf":"other"}: its EOS identity was
#   minted through the Xbox Live external credential. The bot's device_auth EOS
#   token has no "eat", so the matchmaker ignores PlatformGroup=XBX and drops it
#   into the "Any" pool. The lever is the token's eat:xbl binding, minted at EOS
#   Connect (api.epicgames.dev/auth/v1/oauth/token), not any ticket attribute.
# FiddlerFirstTicketXBX.js:5-7 proposes Platform=XBL/PlatformGroup=XBL/
# InputType=GAMEPAD -- wrong on all three; the real client is Windows/XBX/KBM.
CROSSPLAY_PROFILES: Dict[str, Dict[str, str]] = {
    "msft": {
        "key": "msft",
        "label": "Microsoft / Xbox crossplay",
        "platform": "Windows",
        "platform_group": "XBX",
        "input_type": "KBM",
        "legacy_platform": "Windows",
        "legacy_party_flag": "party.WIN",
        "legacy_input_flag": "input.KBM",
        "legacy_group_id": "XBX",
        "legacy_crossplay_optout": "false",
    },
    # Crossplay off. The opt-out exists only as a legacy query parameter
    # (player.option.crossplayOptOut); the EOS v2 attribute set has no
    # equivalent, so on the v2 path this profile is identical to "msft".
    # [source lobby_bot.py legacy query, captured key | value "true" NOT yet
    #  confirmed accepted by the legacy service]
    "msft_only": {
        "key": "msft_only",
        "label": "Microsoft / Xbox only, crossplay off",
        "platform": "Windows",
        "platform_group": "XBX",
        "input_type": "KBM",
        "legacy_platform": "Windows",
        "legacy_party_flag": "party.WIN",
        "legacy_input_flag": "input.KBM",
        "legacy_group_id": "XBX",
        "legacy_crossplay_optout": "true",
    },
    "pc": {
        "key": "pc",
        "label": "PC default / group All",
        "platform": "Windows",
        "platform_group": "All",
        "input_type": "KBM",
        "legacy_platform": "Windows",
        "legacy_party_flag": "party.WIN",
        "legacy_input_flag": "input.KBM",
        "legacy_group_id": "All",
        "legacy_crossplay_optout": "false",
    },
}

MM_CROSSPLAY = os.getenv("MM_CROSSPLAY", "msft").strip().lower() or "msft"
if MM_CROSSPLAY not in CROSSPLAY_PROFILES:
    MM_CROSSPLAY = "msft"

# Single-attribute overrides. Blank = use the profile value. Kept under the old
# names so an existing .env keeps working; they apply to every profile.
MM_PLATFORM_GROUP = os.getenv("MM_PLATFORM_GROUP", "").strip()
MM_PLATFORM = os.getenv("MM_PLATFORM", "").strip()
MM_INPUT_TYPE = os.getenv("MM_INPUT_TYPE", "").strip()


def crossplay_profile(name: str = "") -> Dict[str, str]:
    """Resolve a run's crossplay profile, applying the MM_* overrides."""
    key = (name or MM_CROSSPLAY).strip().lower()
    profile = dict(CROSSPLAY_PROFILES.get(key, CROSSPLAY_PROFILES[MM_CROSSPLAY]))
    if MM_PLATFORM:
        profile["platform"] = MM_PLATFORM
        profile["legacy_platform"] = MM_PLATFORM
        profile["legacy_party_flag"] = f"party.{MM_PLATFORM}"
    if MM_PLATFORM_GROUP:
        profile["platform_group"] = MM_PLATFORM_GROUP
        profile["legacy_group_id"] = MM_PLATFORM_GROUP
    if MM_INPUT_TYPE:
        profile["input_type"] = MM_INPUT_TYPE
        profile["legacy_input_flag"] = f"input.{MM_INPUT_TYPE}"
    return profile


CROSSPLAY_CHOICES = [
    app_commands.Choice(name=CROSSPLAY_PROFILES["msft"]["label"], value="msft"),
    app_commands.Choice(name=CROSSPLAY_PROFILES["msft_only"]["label"], value="msft_only"),
    app_commands.Choice(name=CROSSPLAY_PROFILES["pc"]["label"], value="pc"),
]
MM_HEARTBEAT_INTERVAL = max(5.0, float(os.getenv("MM_HEARTBEAT_INTERVAL", "15")))

FIDDLER_PROXY = os.getenv("FIDDLER_PROXY", "").strip() or None

ALLOWED_USERS: Set[int] = {
    int(x.strip())
    for x in os.getenv("DISCORD_OWNER_IDS", "").split(",")
    if x.strip().isdigit()
}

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


def _use_legacy_for_playlist(playlist: str) -> bool:
    playlist = playlist.lower()
    return any(playlist.startswith(prefix) for prefix in LEGACY_PLAYLIST_PREFIXES)


def normalize_account(raw: Dict[str, Any]) -> Optional[Dict[str, str]]:
    account_id = _first(raw, "accountId", "account_id")
    if not account_id:
        return None
    if raw.get("xbl_refresh"):
        result: Dict[str, str] = {"accountId": account_id, "xbl_refresh": "1"}
        account_name = _first(raw, "accountName", "displayName", "display_name")
        if account_name:
            result["accountName"] = account_name
        return result
    device_id = _first(raw, "deviceId", "device_id")
    secret = _first(raw, "secret")
    if not device_id or not secret:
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
            raw_accounts = data.get("accounts", data if isinstance(data, list) else [])
            for raw in raw_accounts:
                if isinstance(raw, dict):
                    account = normalize_account(raw)
                    if account:
                        accounts.append(account)
        except Exception as exc:
            print(f"[MM] Failed to read accounts.json: {exc}")
    if not accounts and os.path.exists(LEGACY_DEVICE_AUTH_FILE):
        try:
            with open(LEGACY_DEVICE_AUTH_FILE, "r", encoding="utf-8") as f:
                legacy = json.load(f)
            account = normalize_account(legacy)
            if account:
                accounts.append(account)
        except Exception as exc:
            print(f"[MM] Failed to read lobby_device_auth.json: {exc}")
    return accounts


def calc_checksum(payload: str, signature: str) -> str:
    plaintext = payload[10:20] + "Don'tMessWithMMS" + signature[2:10]
    digest = hashlib.sha1(plaintext.encode("utf-16le")).digest()
    return digest[2:10].hex().upper()


@dataclass
class MMRun:
    total: int
    playlist: str
    region: str
    crossplay: str = MM_CROSSPLAY
    connected: Set[str] = field(default_factory=set)
    queued: Set[str] = field(default_factory=set)
    matched: Set[str] = field(default_factory=set)
    played: Set[str] = field(default_factory=set)
    failed: Set[str] = field(default_factory=set)
    sessions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    grouping: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    match_id: Optional[str] = None
    errors: Dict[str, str] = field(default_factory=dict)
    tasks: List[asyncio.Task] = field(default_factory=list)
    sockets: Dict[str, aiohttp.ClientWebSocketResponse] = field(default_factory=dict)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    edit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    assignments: int = 0
    requeues: int = 0
    ticket_barrier: Optional[asyncio.Barrier] = None
    ws_barrier: Optional[asyncio.Barrier] = None
    started_at: float = field(default_factory=time.monotonic)
    run_id: int = 0
    owner_id: int = 0
    account_ids: List[str] = field(default_factory=list)
    interaction: Optional[Any] = None
    leader_id: Optional[str] = None
    leader_session_event: asyncio.Event = field(default_factory=asyncio.Event)
    leader_session_info: Optional[Dict[str, Any]] = None


class LobbyBot(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.active_runs: Dict[int, Dict[int, MMRun]] = {}
        self.next_run_id: Dict[int, int] = {}
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=None)
        self.http = aiohttp.ClientSession(timeout=timeout)
        self.mm_ssl_context = ssl.create_default_context()
        self.mm_ssl_context.check_hostname = False
        self.mm_ssl_context.verify_mode = ssl.CERT_NONE

    def allowed(self, user_id: int) -> bool:
        return not ALLOWED_USERS or user_id in ALLOWED_USERS

    @staticmethod
    def run_is_active(run: MMRun) -> bool:
        if run.stop_event.is_set():
            return False
        return not run.tasks or any(not task.done() for task in run.tasks)

    def accounts_in_use(self) -> Set[str]:
        used: Set[str] = set()
        for runs in self.active_runs.values():
            for run in runs.values():
                if self.run_is_active(run):
                    used.update(run.account_ids)
        return used

    def prune_finished(self, user_id: int) -> None:
        runs = self.active_runs.get(user_id)
        if not runs:
            return
        for rid in [rid for rid, run in runs.items() if not self.run_is_active(run)]:
            runs.pop(rid, None)
        if not runs:
            self.active_runs.pop(user_id, None)

    @staticmethod
    def describe_runs(runs: Dict[int, MMRun]) -> str:
        return "\n".join(
            f"`#{rid}`  ·  {run.region}  ·  {run.total} acct  ·  `{run.playlist[:40]}`"
            for rid, run in sorted(runs.items())
        )

    async def cog_unload(self):
        for runs in list(self.active_runs.values()):
            for run in list(runs.values()):
                await self.stop_run(run)
        await self.http.close()

    # --------------------------------------------------------
    # Epic auth / party / ticket helpers
    # --------------------------------------------------------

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
            "User-Agent": FORTNITE_USER_AGENT,
        }
        async with self.http.post(ACCOUNT_OAUTH_URL, data=form, headers=headers, proxy=FIDDLER_PROXY) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                raise RuntimeError(body.get("errorMessage") or body.get("errorCode") or f"OAuth HTTP {response.status}")
            token = body.get("access_token")
            if not token:
                raise RuntimeError("Epic OAuth response did not include access_token")
            return token

    async def get_eos_identity(self, account: Dict[str, str]):
        return await authenticate_account(
            self.http,
            account=account,
            basic_token=FORTNITE_BASIC_TOKEN,
            deployment_id=MM_DEPLOYMENT_ID,
            proxy=FIDDLER_PROXY,
        )

    async def create_party(self, account: Dict[str, str], eos_token: str, epic_id_token: str) -> str:
        url = f"{PARTY_INTERNAL_BASE}/parties"
        headers = {
            "Authorization": f"Bearer {eos_token}",
            "User-Agent": FORTNITE_USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "*/*",
        }
        payload = {
            "config": {
                "joinability": "OPEN",
                "discoverability": "INVITE_AND_FORMER",
                "sub_type": "default",
                "type": "DEFAULT",
                "max_size": 16,
                "invite_ttl": 14400,
                "findable": True,
                "crossplay": True,
                "mutable": False,
            },
            "members": [{"accountId": account["accountId"], "role": "CAPTAIN"}],
        }
        account_short = account["accountId"][:8]
        async with self.http.post(url, json=payload, headers=headers, proxy=FIDDLER_PROXY) as response:
            body = await response.json(content_type=None)
            if response.status not in (200, 201, 204):
                print(f"[MM PARTY ERROR] {account_short} status={response.status} body={body!r}")
                return await self._create_party_public(account, eos_token, epic_id_token)
            party_id = body.get("id") or body.get("partyId") if isinstance(body, dict) else None
            if not party_id:
                print(f"[MM PARTY ERROR] {account_short} no party id in response: {body!r}")
                return await self._create_party_public(account, eos_token, epic_id_token)
            print(f"[MM PARTY] {account_short} created party {party_id}")
            return str(party_id)

    async def _create_party_public(self, account: Dict[str, str], eos_token: str, epic_id_token: str) -> str:
        url = f"{PARTY_API_BASE}/{MM_DEPLOYMENT_ID}/parties"
        headers = {
            "Authorization": f"Bearer {eos_token}",
            "User-Agent": FORTNITE_USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "*/*",
        }
        payload = {
            "config": {
                "joinability": "OPEN",
                "discoverability": "INVITE_AND_FORMER",
                "sub_type": "default",
                "type": "DEFAULT",
                "max_size": 16,
                "invite_ttl": 14400,
                "findable": True,
                "crossplay": True,
                "mutable": False,
            },
            "members": [{"accountId": account["accountId"], "role": "CAPTAIN"}],
        }
        account_short = account["accountId"][:8]
        async with self.http.post(url, json=payload, headers=headers, proxy=FIDDLER_PROXY) as response:
            body = await response.json(content_type=None)
            if response.status not in (200, 201, 204):
                print(f"[MM PARTY PUBLIC ERROR] {account_short} status={response.status} body={body!r}")
                return secrets.token_hex(16)
            party_id = body.get("id") or body.get("partyId") if isinstance(body, dict) else None
            if not party_id:
                return secrets.token_hex(16)
            print(f"[MM PARTY] {account_short} created public party {party_id}")
            return str(party_id)

    async def get_ticket(self, account: Dict[str, str], eos_token: str, epic_id_token: str, product_user_id: str, playlist: str, region: str, crossplay: str = "") -> Dict[str, Any]:
        playlist = playlist.lower()
        profile = crossplay_profile(crossplay)
        if _use_legacy_for_playlist(playlist):
            return await self._get_ticket_legacy(account, eos_token, playlist, region, profile)
        return await self._get_ticket_v2(account, eos_token, epic_id_token, product_user_id, playlist, region, profile)

    async def _get_ticket_v2(self, account: Dict[str, str], eos_token: str, epic_id_token: str, product_user_id: str, playlist: str, region: str, profile: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        profile = profile or crossplay_profile()
        ticket_id = secrets.token_hex(16)
        account_id = account["accountId"]
        short_id = account_id[:8]

        party_hex = await self.create_party(account, eos_token, epic_id_token)
        social_party_id = f"{party_hex}-{FORTNITE_BUILD_ID}-default"
        player_identity = product_user_id or account_id

        subregions = ["DE", "GB", "FR", "VA", "OH", "IA", "TX", "IL", "MX", "NCAL", "OR", "BAH", "MUM", "TOK", "SAO", "SYD"]
        subregion_pings = {"VA": 93, "OH": 109, "IA": 110, "TX": 125, "MX": 150, "NCAL": 153, "OR": 157, "GB": 19, "DE": 19, "FR": 26, "SYD": 295, "SAO": 253, "TOK": 236, "IL": 125, "BAH": 171, "MUM": 195, "BE": 17, "SE": 35, "SE2": 40, "IT": 51, "MY": 177, "SG": 185, "ZA": 204, "TW": 217, "CL": 219}

        body = {
            "playerId": player_identity,
            "partyMembers": [player_identity],
            "attributes": {
                "/Fortnite.com/Matchmaking:SocialPartyId": social_party_id,
                "/Fortnite.com/Matchmaking:BuildId": FORTNITE_BUILD_ID,
                "/Fortnite.com/Matchmaking:LinkCode": playlist,
                "/Fortnite.com/Matchmaking:PlaylistVersion": int(FORTNITE_PLAYLIST_VERSION),
                "/Fortnite.com/Matchmaking:Region": region,
                "/Fortnite.com/Matchmaking:SubRegion": subregions,
                "/Fortnite.com/Matchmaking:SubRegionPings": subregion_pings,
                "/Fortnite.com/Matchmaking:Platform": profile["platform"],
                "/Fortnite.com/Matchmaking:InputType": profile["input_type"],
                "/Fortnite.com/Matchmaking:Microphone": "Disabled",
                "/Fortnite.com/Matchmaking:PlatformGroup": profile["platform_group"],
                "/Fortnite.com/Matchmaking:Language": "en",
                "/Fortnite.com/Matchmaking:SquadFill": "NoFill",
                "/Fortnite.com/BattleRoyale/Matchmaking:TeamSize": "Solo",
                "/Fortnite.com/BattleRoyale/Matchmaking:BuildMode": "Zero",
                "/Fortnite.com/Matchmaking:Ranked": "Unranked",
            },
        }

        url = f"{MM_V2_BASE}/{MM_DEPLOYMENT_ID}/ticket/join?ticketId={ticket_id}"
        headers = {
            "Authorization": f"Bearer {eos_token}",
            "User-Agent": FORTNITE_USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "*/*",
        }

        account_name = account.get("accountName") or short_id
        print(f"[MM TICKET v2] {account_name} ({short_id}) ticketId={ticket_id} player={player_identity[:8]} playlist={playlist} region={region} crossplay={profile['key']} platform={profile['platform']} pg={profile['platform_group']} input={profile['input_type']} party={party_hex}")

        async with self.http.post(url, json=body, headers=headers, proxy=FIDDLER_PROXY) as response:
            resp_body = await response.json(content_type=None)
            if response.status != 200:
                print(f"[MM TICKET v2 ERROR] {account_name} ({short_id}) status={response.status} body={resp_body!r}")
                code = resp_body.get("errorCode") if isinstance(resp_body, dict) else None
                message = resp_body.get("errorMessage") if isinstance(resp_body, dict) else None
                raise RuntimeError(code or message or f"matchmaking ticket HTTP {response.status}")

            print(f"[MM TICKET v2 OK] {account_name} ({short_id}) ticketId={ticket_id}")
            return {
                "backend": "v2",
                "ticketId": ticket_id,
                "deploymentId": MM_DEPLOYMENT_ID,
            }

    async def _get_ticket_legacy(self, account: Dict[str, str], eos_token: str, playlist: str, region: str, profile: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        profile = profile or crossplay_profile()
        party_id = f"{secrets.token_hex(16)}-{FORTNITE_BUILD_ID}-default"
        query = {
            "partyPlayerIds": account["accountId"],
            "bucketId": f"{FORTNITE_BUILD_ID}:{FORTNITE_PLAYLIST_VERSION}:{region}:{playlist}",
            "player.platform": profile["legacy_platform"],
            "player.subregions": "GB,FR,DE,VA,OH,BAH,IA,TX,MX,NCAL,OR,SAO,TOK,SYD",
            "player.option.playlist": playlist,
            "player.option.regionId": region,
            "player.option.buildId": FORTNITE_BUILD_ID,
            "player.option.hotfixId": "1",
            "player.option.groupId": profile["legacy_group_id"],
            "player.option.linkCode": playlist,
            profile["legacy_party_flag"]: "true",
            profile["legacy_input_flag"]: "true",
            "player.input": profile["input_type"],
            "player.option.microphoneEnabled": "true",
            "player.option.uiLanguage": "en",
            "player.option.crossplayOptOut": profile["legacy_crossplay_optout"],
            "player.option.preserveSquad": "false",
            "player.option.privateMMS": "false",
            "player.option.fillTeam": "false",
            "player.option.partyId": party_id,
            "player.option.splitScreen": "false",
        }
        url = f"{MM_BASE}/fortnite/api/game/v2/matchmakingservice/ticket/player/{account['accountId']}?{urlencode(query)}"
        headers = {"Authorization": f"Bearer {eos_token}", "User-Agent": FORTNITE_USER_AGENT, "Accept": "*/*"}

        async with self.http.get(url, headers=headers, proxy=FIDDLER_PROXY) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                code = body.get("errorCode") if isinstance(body, dict) else None
                message = body.get("errorMessage") if isinstance(body, dict) else None
                raise RuntimeError(code or message or f"legacy ticket HTTP {response.status}")
            for key in ("payload", "signature", "serviceUrl", "ticketType"):
                if not body.get(key):
                    raise RuntimeError(f"legacy ticket missing {key}")
            return {"backend": "legacy", "payload": body["payload"], "signature": body["signature"], "serviceUrl": body["serviceUrl"], "ticketType": body["ticketType"]}

    # --------------------------------------------------------
    # v2 heartbeat poller
    # --------------------------------------------------------

    async def _v2_heartbeat_loop(self, run: MMRun, account: Dict[str, str], token: str, ticket_id: str, stop_event: asyncio.Event, interaction: discord.Interaction = None) -> Optional[Dict[str, Any]]:
        url = f"{MM_V2_BASE}/{MM_DEPLOYMENT_ID}/ticket/{ticket_id}/heartbeat"
        headers = {"Authorization": f"Bearer {token}", "User-Agent": FORTNITE_USER_AGENT, "Accept": "*/*"}
        short_id = account["accountId"][:8]
        interval = MM_HEARTBEAT_INTERVAL

        while not stop_event.is_set() and not run.stop_event.is_set():
            try:
                async with self.http.put(url, headers=headers, proxy=FIDDLER_PROXY) as response:
                    body = await response.json(content_type=None)
                    if response.status != 200:
                        print(f"[MM HEARTBEAT] {short_id} http={response.status} body={body!r}")
                        return None
                    print(f"[MM HEARTBEAT] {short_id} body={body!r}")
                    state = body.get("ticketState") if isinstance(body, dict) else None

                    if state == "MATCHMAKING":
                        if interaction:
                            await self.update_status(interaction, run)
                    else:
                        match_info = self._extract_match_from_heartbeat(body)
                        if match_info:
                            print(f"[MM HEARTBEAT] {short_id} MATCH FOUND state={state!r} match={match_info}")
                            return match_info
                        print(f"[MM HEARTBEAT] {short_id} ticketState={state!r} — no match data; stopping")
                        return None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[MM HEARTBEAT] {short_id} error={exc}")
                return None

            elapsed = 0.0
            while elapsed < interval:
                tick = min(5.0, interval - elapsed)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=tick)
                    return None
                except asyncio.TimeoutError:
                    elapsed += tick
                    if interaction and elapsed < interval:
                        await self.update_status(interaction, run)
        return None

    @staticmethod
    def _extract_match_from_heartbeat(body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        v2 heartbeat MATCH_ASSIGNED body:
        {"ticketState": "MATCH_ASSIGNED",
         "terminalStateDetail": {"payload": "<JWT>", "type": "mms/v2.player_match_assignment/v1.jwt"}}

        JWT payload:
        {"session": {"id": "{sid}:{srv}:rsv", "attributes": {"sessionId": "{sid}", ...}},
         "match": {"matchId": "..."}}
        """
        if not isinstance(body, dict):
            return None

        state = body.get("ticketState")
        if state not in ("MATCH_ASSIGNED", "PLAY", "FOUND"):
            return None

        terminal = body.get("terminalStateDetail") or {}
        jwt_token = terminal.get("payload") if isinstance(terminal, dict) else None

        if jwt_token and isinstance(jwt_token, str):
            try:
                parts = jwt_token.split(".")
                if len(parts) >= 2:
                    seg = parts[1] + "=" * (-len(parts[1]) % 4)
                    decoded = json.loads(base64.urlsafe_b64decode(seg))
                    match = decoded.get("match") or {}
                    session = decoded.get("session") or {}
                    attrs = session.get("attributes") or {}
                    match_id = match.get("matchId")
                    session_full = session.get("id") or ""
                    session_id = attrs.get("sessionId") or (session_full.split(":")[0] if session_full else None)
                    if match_id or session_id:
                        return {
                            "matchId": str(match_id) if match_id else None,
                            "sessionId": str(session_id) if session_id else None,
                            "sessionFull": str(session_full) if session_full else None,
                            "jwt": jwt_token,
                        }
            except Exception as exc:
                print(f"[MM HEARTBEAT] failed to decode JWT payload: {exc}")

        mid = body.get("matchId")
        sid = body.get("sessionId")
        if mid or sid:
            return {"matchId": str(mid) if mid else None, "sessionId": str(sid) if sid else None}

        return None

    # --------------------------------------------------------
    # Session handoff after match found
    # --------------------------------------------------------

    async def _join_session(self, account: Dict[str, str], fortnite_token: str, session_id: str) -> Dict[str, Any]:
        short_id = account["accountId"][:8]
        account_id = account["accountId"]

        session_url = f"{MM_BASE}/fortnite/api/matchmaking/session/{session_id}"
        headers = {"Authorization": f"Bearer {fortnite_token}", "User-Agent": FORTNITE_USER_AGENT, "Accept": "*/*", "Content-Type": "application/json"}
        async with self.http.get(session_url, headers=headers, proxy=FIDDLER_PROXY) as response:
            body = await response.json(content_type=None)
            if response.status != 200:
                raise RuntimeError(f"session HTTP {response.status} body={body!r}")
            attrs = body.get("attributes") if isinstance(body.get("attributes"), dict) else {}
            session_key = attrs.get("SESSIONKEY_s") or body.get("SESSIONKEY_s")
            server_address = body.get("serverAddress") or attrs.get("SERVERADDRESS_s")
            server_port = body.get("serverPort")
            print(f"[MM SESSION] {_mm_log_time()} {short_id} sessionId={session_id!r} serverAddress={server_address!r} serverPort={server_port!r} hasSessionKey={bool(session_key)}")

        if session_key:
            token_url = (
                f"{MM_BASE}/fortnite/api/gamesession/v2/account/{account_id}/token/{session_id}"
                f"?sessionKey={session_key}"
            )
            async with self.http.post(token_url, headers=headers, proxy=FIDDLER_PROXY) as response:
                body = await response.json(content_type=None)
                print(f"[MM GAMESESSION TOKEN] {short_id} status={response.status} body={body!r}")

        if session_key:
            join_url = (
                f"{MM_BASE}/fortnite/api/matchmaking/session/{session_id}/join"
                f"?accountId={account_id}&sessionKey={session_key}"
            )
            async with self.http.post(join_url, headers=headers, proxy=FIDDLER_PROXY) as response:
                print(f"[MM SESSION JOIN] {short_id} status={response.status}")

        return {
            "id": session_id,
            "serverAddress": server_address,
            "serverPort": server_port,
            "hasSessionKey": bool(session_key),
        }

    # --------------------------------------------------------
    # Discord status
    # --------------------------------------------------------

    @staticmethod
    def _progress_bar(value: int, total: int, width: int = 12) -> str:
        if total <= 0:
            return "░" * width
        filled = max(0, min(width, round(width * value / total)))
        return "█" * filled + "░" * (width - filled)

    def build_embed(self, run: MMRun) -> discord.Embed:
        match_groups: Dict[str, int] = {}
        session_groups: Dict[str, int] = {}
        for data in run.grouping.values():
            mid = data.get("matchId")
            sid = data.get("sessionId")
            if mid:
                match_groups[str(mid)] = match_groups.get(str(mid), 0) + 1
            if sid:
                session_groups[str(sid)] = session_groups.get(str(sid), 0) + 1

        profile = crossplay_profile(run.crossplay)
        data = render_dashboard(
            total=run.total, playlist=run.playlist, region=run.region,
            crossplay=f"{profile['label']} · `{profile['platform']}`/`{profile['platform_group']}`/`{profile['input_type']}`",
            connected=len(run.connected), queued=len(run.queued), matched=len(run.matched),
            played=len(run.played), failed=len(run.failed),
            elapsed=int(time.monotonic() - run.started_at),
            stopping=run.stop_event.is_set(), has_match=bool(run.match_id),
            match_groups=match_groups, session_groups=session_groups,
            errors=list(run.errors.values()), assignments=run.assignments, requeues=run.requeues,
            persistent=MM_PERSISTENT_POOL, retry_delay=MM_REQUEUE_DELAY,
            run_id=run.run_id or None,
        )
        return discord.Embed.from_dict(data)

    async def update_status(self, interaction: discord.Interaction, run: MMRun) -> None:
        async with run.edit_lock:
            try:
                await interaction.edit_original_response(embed=self.build_embed(run), content=None)
            except discord.HTTPException:
                pass

    # --------------------------------------------------------
    # One account's MM flow
    # --------------------------------------------------------

    async def run_account(self, interaction: discord.Interaction, run: MMRun, account: Dict[str, str]) -> None:
        account_id = account["accountId"]
        short_id = account_id[:8]
        cycle = 0

        while not run.stop_event.is_set():
            cycle += 1
            ws: Optional[aiohttp.ClientWebSocketResponse] = None
            connected_at: Optional[float] = None
            assigned_this_cycle = False
            heartbeat_stop: Optional[asyncio.Event] = None
            heartbeat_task: Optional[asyncio.Task] = None

            def life(event: str, detail: str = "") -> None:
                elapsed = f" +{time.monotonic() - connected_at:.3f}s" if connected_at is not None else ""
                suffix = f" {detail}" if detail else ""
                print(f"[MM LIFE] {_mm_log_time()} {short_id}{elapsed} CYCLE={cycle} {event}{suffix}")

            try:
                run.connected.discard(account_id)
                run.queued.discard(account_id)
                run.matched.discard(account_id)
                run.played.discard(account_id)
                run.sessions.pop(account_id, None)

                life("AUTH_START")
                if account.get("xbl_refresh"):
                    eos_identity = await xbl_refresh_to_eos(self.http, account_id=account_id, proxy=FIDDLER_PROXY)
                    fortnite_token = eos_identity.fortnite_access_token
                    life("XBL_REFRESH_OK")
                else:
                    fortnite_token = await self.authenticate_device(account)
                    eos_identity = await self.get_eos_identity(account)
                eos_token = eos_identity.access_token
                epic_id_token = eos_identity.epic_id_token
                product_user_id = eos_identity.product_user_id
                life("AUTH_OK", f"puuid={product_user_id[:8]}")

                if run.ticket_barrier is not None:
                    try:
                        await asyncio.wait_for(run.ticket_barrier.wait(), timeout=MM_SYNC_TIMEOUT)
                    except (asyncio.TimeoutError, asyncio.BrokenBarrierError):
                        pass

                ticket = await self.get_ticket(account, eos_token, epic_id_token, product_user_id, run.playlist, run.region, run.crossplay)
                life("TICKET_OK", f"backend={ticket.get('backend')!r}")

                backend = ticket.get("backend", "legacy")

                if backend == "v2":
                    run.queued.add(account_id)
                    await self.update_status(interaction, run)

                    heartbeat_stop = asyncio.Event()
                    heartbeat_task = asyncio.create_task(
                        self._v2_heartbeat_loop(run, account, eos_token, ticket["ticketId"], heartbeat_stop, interaction)
                    )

                    stop_task = asyncio.create_task(run.stop_event.wait())
                    done, _ = await asyncio.wait(
                        {heartbeat_task, stop_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    stop_task.cancel()

                    match_info = None
                    if heartbeat_task in done and not heartbeat_task.cancelled():
                        try:
                            match_info = heartbeat_task.result()
                        except Exception as exc:
                            print(f"[MM HEARTBEAT] {short_id} raised {exc}")
                    heartbeat_stop.set()
                    if not heartbeat_task.done():
                        heartbeat_task.cancel()
                        try:
                            await heartbeat_task
                        except (asyncio.CancelledError, Exception):
                            pass

                    if match_info:
                        run.queued.discard(account_id)
                        run.match_id = match_info.get("matchId") or run.match_id
                        run.matched.add(account_id)
                        assigned_this_cycle = True
                        session_id = match_info.get("sessionId")
                        if session_id:
                            try:
                                session_info = await self._join_session(account, fortnite_token, str(session_id))
                                existing = run.sessions.get(account_id, {})
                                existing.update(session_info)
                                existing["matchId"] = match_info.get("matchId")
                                existing["sessionId"] = str(session_id)
                                run.sessions[account_id] = existing
                                run.grouping[account_id] = dict(existing)
                                run.played.add(account_id)
                                run.assignments += 1
                            except Exception as exc:
                                print(f"[MM SESSION JOIN ERROR] {short_id} {exc}")
                                run.errors[account_id] = f"{short_id}: session join failed: {exc}"
                        await self.update_status(interaction, run)
                    else:
                        run.failed.add(account_id)
                        run.errors[account_id] = f"{short_id}: heartbeat stopped without match"
                        await self.update_status(interaction, run)

                else:
                    service_url = ticket["serviceUrl"]
                    checksum = calc_checksum(ticket["payload"], ticket["signature"])
                    mms_auth = " ".join(["Epic-Signed", ticket["ticketType"], ticket["payload"], ticket["signature"], checksum])
                    origin = service_url.replace("wss://", "https://").replace("ws://", "http://")
                    headers = {"Authorization": mms_auth, "Origin": origin, "User-Agent": FORTNITE_USER_AGENT}

                    if run.ws_barrier is not None:
                        try:
                            await asyncio.wait_for(run.ws_barrier.wait(), timeout=MM_SYNC_TIMEOUT)
                        except (asyncio.TimeoutError, asyncio.BrokenBarrierError):
                            pass

                    life("WS_CONNECT_START")
                    ws = await self.http.ws_connect(service_url, headers=headers, compress=0, ssl=self.mm_ssl_context, proxy=FIDDLER_PROXY, heartbeat=30)
                    connected_at = time.monotonic()
                    life("WS_CONNECTED")
                    run.sockets[account_id] = ws
                    run.connected.add(account_id)
                    run.failed.discard(account_id)
                    await self.update_status(interaction, run)

                    async for msg in ws:
                        elapsed = time.monotonic() - connected_at if connected_at is not None else 0.0
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            raw = msg.data
                            try:
                                message = json.loads(raw)
                                safe_message = _safe_ws_log(message)
                                print(f"[MM WS] {_mm_log_time()} {short_id} +{elapsed:.3f}s TEXT {json.dumps(safe_message, ensure_ascii=False, sort_keys=True)}")
                            except json.JSONDecodeError:
                                continue
                            payload = message.get("payload") or {}
                            if not isinstance(payload, dict):
                                continue
                            state = payload.get("state")
                            if state == "Queued":
                                run.queued.add(account_id)
                                run.failed.discard(account_id)
                                await self.update_status(interaction, run)
                            if payload.get("matchId"):
                                run.queued.discard(account_id)
                                run.match_id = str(payload.get("matchId"))
                                run.matched.add(account_id)
                                existing = run.sessions.get(account_id, {})
                                existing.update({"matchId": payload.get("matchId"), "sessionId": payload.get("sessionId") or existing.get("sessionId")})
                                run.sessions[account_id] = existing
                                run.grouping[account_id] = dict(existing)
                                await self.update_status(interaction, run)
                            if message.get("name") == "Play":
                                session_id = payload.get("sessionId")
                                run.played.add(account_id)
                                existing_group = run.grouping.get(account_id, {})
                                if payload.get("matchId"):
                                    existing_group["matchId"] = str(payload.get("matchId"))
                                if session_id:
                                    existing_group["sessionId"] = str(session_id)
                                run.grouping[account_id] = existing_group
                                run.assignments += 1
                                assigned_this_cycle = True
                                await self.update_status(interaction, run)
                                if MM_PERSISTENT_POOL:
                                    break
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                        if run.stop_event.is_set():
                            break

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                run.failed.add(account_id)
                run.errors[account_id] = f"{short_id}: {type(exc).__name__}: {exc}"
                life("FAILED", f"{type(exc).__name__}: {exc}")
                traceback.print_exc()
                await self.update_status(interaction, run)
            finally:
                if heartbeat_stop is not None:
                    heartbeat_stop.set()
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except (asyncio.CancelledError, Exception):
                        pass
                run.sockets.pop(account_id, None)
                run.connected.discard(account_id)
                if ws is not None and not ws.closed:
                    try:
                        await ws.close()
                    except Exception:
                        pass

            if run.stop_event.is_set() or not MM_PERSISTENT_POOL:
                break

            run.queued.discard(account_id)
            run.matched.discard(account_id)
            run.played.discard(account_id)
            run.sessions.pop(account_id, None)
            run.requeues += 1
            await self.update_status(interaction, run)

            delay = MM_REQUEUE_DELAY if assigned_this_cycle else MM_ERROR_RETRY_DELAY
            try:
                await asyncio.wait_for(run.stop_event.wait(), timeout=delay)
                break
            except asyncio.TimeoutError:
                pass

            if run.ticket_barrier is not None:
                try:
                    await asyncio.wait_for(run.ticket_barrier.wait(), timeout=MM_SYNC_TIMEOUT)
                except (asyncio.TimeoutError, asyncio.BrokenBarrierError):
                    pass

    async def stop_run(self, run: MMRun) -> None:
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
        run.sockets.clear()

    # ========================================================
    # /mm etc.
    # ========================================================

    @app_commands.command(name="mm", description="Start a run and choose playlist, region, account count, and crossplay pool")
    @app_commands.describe(playlistid="Playlist ID (leave blank to use the configured default)", region="Region to use (defaults to your configured region)", count="How many accounts to use for this run (1–MAX_MM_BOTS; defaults to all free accounts)", crossplay="Crossplay pool to queue in (defaults to Microsoft/Xbox)")
    @app_commands.choices(region=REGION_CHOICES, crossplay=CROSSPLAY_CHOICES)
    async def mm(self, interaction: discord.Interaction, playlistid: Optional[str] = None, region: Optional[app_commands.Choice[str]] = None, count: Optional[int] = None, crossplay: Optional[app_commands.Choice[str]] = None):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message(embed=discord.Embed(title="🔒 Access restricted", description="You don’t have permission to use this command.", color=discord.Color.red()), ephemeral=False)

        await interaction.response.defer(ephemeral=False)

        uid = interaction.user.id
        self.prune_finished(uid)
        user_runs = self.active_runs.get(uid, {})
        if len(user_runs) >= MAX_RUNS_PER_USER:
            return await interaction.edit_original_response(embed=discord.Embed(title="⚠️ Run limit reached", description=f"You already have **{len(user_runs)}** runs going (limit {MAX_RUNS_PER_USER}).\nStop one with `/mmstop run:<number>` first.\n\n" + self.describe_runs(user_runs), color=discord.Color.orange()))

        configured_accounts = load_accounts()
        if not configured_accounts:
            return await interaction.edit_original_response(embed=discord.Embed(title="📭 No accounts found", description="No valid accounts are configured. Check `accounts.json` and try again.", color=discord.Color.orange()))
        if count is not None and (count < 1 or count > MAX_MM_BOTS):
            return await interaction.edit_original_response(embed=discord.Embed(title="⚠️ Invalid account count", description=f"Choose between **1** and **{MAX_MM_BOTS}** accounts.", color=discord.Color.orange()))

        used = self.accounts_in_use()
        free_accounts = [a for a in configured_accounts if a["accountId"] not in used]
        if not free_accounts:
            return await interaction.edit_original_response(embed=discord.Embed(title="🔒 All accounts are busy", description=f"All **{len(configured_accounts)}** accounts are inside running queues.\nStop a run with `/mmstop`, or add more accounts to `accounts.json`.", color=discord.Color.orange()))
        if count is not None and count > len(free_accounts):
            return await interaction.edit_original_response(embed=discord.Embed(title="📭 Not enough free accounts", description=f"You asked for **{count}**, but only **{len(free_accounts)}** of **{len(configured_accounts)}** accounts are free right now ({len(used)} in other runs).\nChoose a lower count or stop another run.", color=discord.Color.orange()))

        bots = min(count if count is not None else len(free_accounts), MAX_MM_BOTS, len(free_accounts))
        chosen = free_accounts[:bots]

        playlist = (playlistid or DEFAULT_PLAYLIST).strip().lower()
        selected_region = region.value if region else DEFAULT_REGION
        selected_crossplay = crossplay.value if crossplay else MM_CROSSPLAY
        run_id = self.next_run_id.get(uid, 0) + 1
        self.next_run_id[uid] = run_id
        run = MMRun(total=bots, playlist=playlist, region=selected_region, crossplay=selected_crossplay)
        run.run_id = run_id
        run.owner_id = uid
        run.account_ids = [a["accountId"] for a in chosen]
        run.interaction = interaction
        run.ticket_barrier = asyncio.Barrier(bots)
        run.ws_barrier = asyncio.Barrier(bots)
        self.active_runs.setdefault(uid, {})[run_id] = run

        await interaction.edit_original_response(embed=self.build_embed(run), content=None)

        for account in chosen:
            task = asyncio.create_task(self.run_account(interaction, run, account))
            run.tasks.append(task)

    @app_commands.command(name="xboxmm", description="Start matchmaking with XBL-authenticated accounts (eat:xbl)")
    @app_commands.describe(playlistid="Playlist link code", region="Region", count="Number of XBL accounts to use")
    @app_commands.choices(region=[
        app_commands.Choice(name=r, value=r) for r in ["EU", "NAE", "NAW", "ASIA", "OCE", "BR", "ME"]
    ])
    async def xboxmm(self, interaction: discord.Interaction, playlistid: Optional[str] = None, region: Optional[app_commands.Choice[str]] = None, count: Optional[int] = None):
        if not self.allowed(interaction.user.id):
            return await interaction.response.send_message(embed=discord.Embed(title="Access restricted", description="You don't have permission to use this command.", color=discord.Color.red()), ephemeral=False)

        await interaction.response.defer(ephemeral=False)

        xbl_accounts = list_xbl_accounts()
        if not xbl_accounts:
            return await interaction.edit_original_response(embed=discord.Embed(title="No XBL accounts", description="No XBL refresh tokens stored.\nCapture tokens with Fiddler and run:\n`python xbl_auth.py --bootstrap '<token>'`", color=discord.Color.orange()))

        uid = interaction.user.id
        self.prune_finished(uid)
        user_runs = self.active_runs.get(uid, {})
        if len(user_runs) >= MAX_RUNS_PER_USER:
            return await interaction.edit_original_response(embed=discord.Embed(title="Run limit reached", description=f"You already have **{len(user_runs)}** runs going (limit {MAX_RUNS_PER_USER}).\nStop one with `/mmstop run:<number>` first.\n\n" + self.describe_runs(user_runs), color=discord.Color.orange()))

        used = self.accounts_in_use()
        free_accounts = [a for a in xbl_accounts if a["accountId"] not in used]
        if not free_accounts:
            return await interaction.edit_original_response(embed=discord.Embed(title="All XBL accounts busy", description=f"All **{len(xbl_accounts)}** XBL accounts are in running queues.\nStop a run with `/mmstop`, or bootstrap more accounts.", color=discord.Color.orange()))

        bots = min(count if count is not None else len(free_accounts), MAX_MM_BOTS, len(free_accounts))
        if count is not None and count > len(free_accounts):
            return await interaction.edit_original_response(embed=discord.Embed(title="Not enough free XBL accounts", description=f"You asked for **{count}**, but only **{len(free_accounts)}** of **{len(xbl_accounts)}** XBL accounts are free.", color=discord.Color.orange()))
        chosen = free_accounts[:bots]

        playlist = (playlistid or DEFAULT_PLAYLIST).strip().lower()
        selected_region = region.value if region else DEFAULT_REGION
        run_id = self.next_run_id.get(uid, 0) + 1
        self.next_run_id[uid] = run_id
        run = MMRun(total=bots, playlist=playlist, region=selected_region, crossplay="msft")
        run.run_id = run_id
        run.owner_id = uid
        run.account_ids = [a["accountId"] for a in chosen]
        run.interaction = interaction
        run.ticket_barrier = asyncio.Barrier(bots)
        run.ws_barrier = asyncio.Barrier(bots)
        self.active_runs.setdefault(uid, {})[run_id] = run

        await interaction.edit_original_response(embed=self.build_embed(run), content=None)

        for account in chosen:
            task = asyncio.create_task(self.run_account(interaction, run, account))
            run.tasks.append(task)

    @app_commands.command(name="mmstatus", description="View your live matchmaking dashboard(s)")
    @app_commands.describe(run="Run number to view (leave blank to see all of your runs)")
    async def mmstatus(self, interaction: discord.Interaction, run: Optional[int] = None):
        runs = self.active_runs.get(interaction.user.id, {})
        if not runs:
            return await interaction.response.send_message(embed=discord.Embed(title="💤 No active run", description="Start one with `/mm` to see live activity here.", color=discord.Color.dark_grey()), ephemeral=False)
        if run is not None:
            target = runs.get(run)
            if not target:
                return await interaction.response.send_message(embed=discord.Embed(title="❓ Unknown run", description=f"You have no run `#{run}`.\n\n" + self.describe_runs(runs), color=discord.Color.orange()), ephemeral=False)
            return await interaction.response.send_message(embed=self.build_embed(target), ephemeral=False)
        embeds = [self.build_embed(r) for _, r in sorted(runs.items())][:10]
        await interaction.response.send_message(embeds=embeds, ephemeral=False)

    @app_commands.command(name="mmstop", description="Safely stop one of your runs, or all of them")
    @app_commands.describe(run="Run number to stop (optional if you only have one run)", stop_all="Stop every run you have going")
    async def mmstop(self, interaction: discord.Interaction, run: Optional[int] = None, stop_all: Optional[bool] = False):
        runs = self.active_runs.get(interaction.user.id, {})
        if not runs:
            return await interaction.response.send_message(embed=discord.Embed(title="ℹ️ Nothing to stop", description="You don’t have an active matchmaking run.", color=discord.Color.dark_grey()), ephemeral=False)

        if stop_all:
            targets = list(runs.values())
        elif run is not None:
            target = runs.get(run)
            if not target:
                return await interaction.response.send_message(embed=discord.Embed(title="❓ Unknown run", description=f"You have no run `#{run}`.\n\n" + self.describe_runs(runs), color=discord.Color.orange()), ephemeral=False)
            targets = [target]
        elif len(runs) == 1:
            targets = list(runs.values())
        else:
            return await interaction.response.send_message(embed=discord.Embed(title="🎛️ Which run?", description="You have several runs going. Use `/mmstop run:<number>` or `/mmstop stop_all:True`.\n\n" + self.describe_runs(runs), color=discord.Color.blurple()), ephemeral=False)

        await interaction.response.defer(ephemeral=False)
        for target in targets:
            runs.pop(target.run_id, None)
        if not runs:
            self.active_runs.pop(interaction.user.id, None)
        await asyncio.gather(*(self.stop_run(t) for t in targets))
        for target in targets:
            if target.interaction is not None:
                await self.update_status(target.interaction, target)

        names = ", ".join(f"#{t.run_id}" for t in sorted(targets, key=lambda t: t.run_id))
        remaining = len(runs)
        embed = discord.Embed(title="🛑 Run stopped" if len(targets) == 1 else "🛑 Runs stopped", description=f"Stopped **{names}**. All workers and connections were closed.\n{remaining} run{'s' if remaining != 1 else ''} still active.", color=discord.Color.green())
        await interaction.edit_original_response(embed=embed, content=None)

    @app_commands.command(name="mmaccounts", description="Check how many valid accounts are configured")
    async def mmaccounts(self, interaction: discord.Interaction):
        accounts = load_accounts()
        count = len(accounts)
        configured_ids = {a["accountId"] for a in accounts}
        in_use = len(self.accounts_in_use() & configured_ids)
        free = count - in_use
        usable = min(count, MAX_MM_BOTS)
        embed = discord.Embed(title="👥  ACCOUNT INVENTORY", description=f"**{count}** valid account{'s' if count != 1 else ''} detected.\n`{self._progress_bar(usable, MAX_MM_BOTS, width=18)}`  **{usable}/{MAX_MM_BOTS}** usable slots", color=discord.Color.green() if count else discord.Color.orange())
        embed.add_field(name="📁 SOURCE", value="`accounts.json`", inline=True)
        embed.add_field(name="⚙️ RUN LIMIT", value=f"`{MAX_MM_BOTS}` accounts", inline=True)
        embed.add_field(name="✅ AVAILABLE", value=f"`{usable}` accounts", inline=True)
        embed.add_field(name="🟢 FREE NOW", value=f"`{free}` accounts", inline=True)
        embed.add_field(name="🔒 IN RUNS", value=f"`{in_use}` accounts", inline=True)
        embed.add_field(name="🎛️ RUN LIMIT", value=f"`{MAX_RUNS_PER_USER}` per user", inline=True)
        embed.set_footer(text="XAU Bot  ·  Credentials are never displayed")
        await interaction.response.send_message(embed=embed, ephemeral=False)


# ============================================================
# /playlists — unchanged
# ============================================================

PLAYLISTS_URL = os.getenv("PLAYLISTS_URL", "https://fortnite-stats.azurewebsites.net/Playlists").strip()
REFRESH_MINUTES = max(5, int(os.getenv("PLAYLISTS_REFRESH_MINUTES", "30") or 30))
PER_PAGE = max(3, min(int(os.getenv("PLAYLISTS_PER_PAGE", "20") or 20), 24))
CACHE_FILE = os.path.join(BASE_DIR, "playlists_cache.json")
MIN_EXPECTED = 20


class _TextExtractor(HTMLParser):
    BLOCK = {"div", "p", "br", "li", "ul", "ol", "section", "article", "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th", "table", "main", "nav"}
    SKIP = {"script", "style", "noscript", "head", "svg"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self.SKIP:
            self._skip_depth += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def html_to_lines(html: str) -> List[str]:
    parser = _TextExtractor()
    parser.feed(html)
    text = "".join(parser.parts)
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


_ID_RE = re.compile(r"Id:\s*([A-Za-z0-9_]+)")


def _num(label: str, text: str) -> Optional[int]:
    m = re.search(label + r":\s*(\d+)", text)
    return int(m.group(1)) if m else None


def _rx(label: str, text: str) -> str:
    m = re.search(label + r":[ \t]*([^\n]*)", text)
    return m.group(1).strip() if m else ""


def parse_playlists(html: str) -> List[Dict[str, Any]]:
    lines = html_to_lines(html)
    text = "\n".join(lines)
    out: List[Dict[str, Any]] = []
    seen = set()
    prev_end = 0
    for i, m in enumerate(_ID_RE.finditer(text)):
        pid = m.group(1)
        chunk = text[prev_end:m.start()]
        prev_end = m.end()
        if pid in seen:
            continue
        chunk_lines = [ln for ln in chunk.splitlines() if ln.strip()]
        stat_idx = next((j for j, ln in enumerate(chunk_lines) if ln.startswith("Min players")), None)
        head = chunk_lines[:stat_idx] if stat_idx is not None else chunk_lines
        if i == 0:
            for j in range(len(head) - 1, -1, -1):
                if head[j].lower() == "fortnite playlists":
                    head = head[j + 1:]
                    break
            else:
                head = head[-3:]
        name = head[0] if head else pid
        rest = head[1:]
        tags = ""
        desc = ""
        if rest:
            last = rest[-1]
            if re.fullmatch(r"[\w\- ]+", last) and not last.endswith("."):
                tags = last
                rest = rest[:-1]
        if rest:
            desc = " ".join(rest)
        date_added = _rx("Date added", chunk)
        out.append({
            "id": pid, "name": name, "description": desc,
            "tags": tags.split(),
            "min_players": _num("Min players", chunk), "max_players": _num("Max players", chunk),
            "max_teams": _num("Max teams", chunk), "team_size": _num("Max team size", chunk),
            "added": date_added, "rating": _rx("RatingType", chunk),
        })
        seen.add(pid)
    return out


def is_hidden(p: Dict[str, Any]) -> bool:
    name = p["name"]
    pid = p["id"].lower()
    if "Disable" in p["tags"]:
        return True
    if name.startswith("[PH") or name.lower().startswith("beantest"):
        return True
    if re.search(r"\btest\b", name, re.I) or "_test" in pid or "_qa" in pid:
        return True
    if p["description"].startswith("[PH"):
        return True
    return False


def mode_label(size: Optional[int]) -> str:
    return {1: "Solo", 2: "Duos", 3: "Trios", 4: "Squads"}.get(size or 0, "")


def added_label(raw: str) -> str:
    try:
        return datetime.strptime(raw, "%A, %B %d, %Y").strftime("%Y-%m-%d") + " (UTC)"
    except ValueError:
        return raw or "unknown"


class PlaylistStore:
    def __init__(self) -> None:
        self.playlists: List[Dict[str, Any]] = []
        self.updated_at: float = 0.0
        self.last_error: str = ""
        self._lock = asyncio.Lock()
        self._load_cache()

    def _load_cache(self) -> None:
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.playlists = data.get("playlists", [])
            self.updated_at = float(data.get("updated_at", 0))
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[PLAYLISTS] Could not read cache: {e}")

    def _save_cache(self) -> None:
        try:
            tmp = CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated_at": self.updated_at, "source": PLAYLISTS_URL, "playlists": self.playlists}, f, ensure_ascii=False)
            os.replace(tmp, CACHE_FILE)
        except Exception as e:
            print(f"[PLAYLISTS] Could not write cache: {e}")

    async def refresh(self) -> bool:
        async with self._lock:
            try:
                timeout = aiohttp.ClientTimeout(total=45)
                headers = {"User-Agent": "Mozilla/5.0 (XAU-Bot playlists updater)"}
                async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                    async with session.get(PLAYLISTS_URL) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"HTTP {resp.status}")
                        html = await resp.text()
                found = await asyncio.get_running_loop().run_in_executor(None, parse_playlists, html)
                if len(found) < MIN_EXPECTED:
                    raise RuntimeError(f"only parsed {len(found)} playlists")
                self.playlists = found
                self.updated_at = time.time()
                self.last_error = ""
                self._save_cache()
                return True
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                print(f"[PLAYLISTS] Refresh failed: {self.last_error}")
                return False

    def view(self, *, show_all: bool, search: Optional[str]) -> List[Dict[str, Any]]:
        items = self.playlists
        if not show_all:
            items = [p for p in items if not is_hidden(p)]
        if search:
            q = search.lower().strip()
            items = [p for p in items if q in p["name"].lower() or q in p["id"].lower()]
        return sorted(items, key=lambda p: (p["name"].lower(), p["id"].lower()))


def _ago(ts: float) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


SOURCE_LABEL = "[Fortnite Stats](https://fortnite-stats.azurewebsites.net/Playlists)"


class PlaylistView(discord.ui.View):
    def __init__(self, store: PlaylistStore, owner_id: int, *, show_all: bool, search: Optional[str]):
        super().__init__(timeout=300)
        self.store = store
        self.owner_id = owner_id
        self.show_all = show_all
        self.search = search
        self.page = 0
        self.message: Optional[discord.Message] = None
        self._sync_buttons()

    def items(self) -> List[Dict[str, Any]]:
        return self.store.view(show_all=self.show_all, search=self.search)

    def pages(self) -> int:
        return max(1, -(-len(self.items()) // PER_PAGE))

    def _sync_buttons(self) -> None:
        total = self.pages()
        self.page = max(0, min(self.page, total - 1))
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= total - 1

    def build_embed(self) -> discord.Embed:
        items = self.items()
        chunk = items[self.page * PER_PAGE:(self.page + 1) * PER_PAGE]
        lines = ["Sorted by playlist name."]
        if self.search:
            lines.append(f"Search: `{self.search[:60]}`")
        lines.append(f"Sources: {SOURCE_LABEL}")
        embed = discord.Embed(title=f"Fortnite Playlists ({len(items)})", description="\n".join(lines), color=discord.Color.blurple())
        if not chunk:
            embed.add_field(name="No results", value="No playlists match that search.", inline=False)
        for p in chunk:
            value = f"ID: `{p['id']}`\nAdded: {added_label(p['added'])}"
            mode = mode_label(p["team_size"])
            if mode:
                value += f"\nMode: {mode}"
            embed.add_field(name=p["name"][:250], value=value[:1000], inline=True)
        embed.set_footer(text=f"Page {self.page + 1} of {self.pages()}  ·  Updated {_ago(self.store.updated_at)}")
        return embed

    async def _update(self, interaction: discord.Interaction) -> None:
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Run `/playlists` yourself to browse.", ephemeral=False)
            return False
        return True

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        await self._update(interaction)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        await self._update(interaction)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class Playlists(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.store = PlaylistStore()

    async def cog_load(self) -> None:
        self.auto_refresh.change_interval(minutes=REFRESH_MINUTES)
        self.auto_refresh.start()

    async def cog_unload(self) -> None:
        self.auto_refresh.cancel()

    @tasks.loop(minutes=30)
    async def auto_refresh(self) -> None:
        try:
            await self.store.refresh()
        except Exception:
            traceback.print_exc()

    @auto_refresh.before_loop
    async def _before_refresh(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(name="playlists", description="Show every Fortnite playlist currently in the game")
    @app_commands.describe(search="Only show playlists whose name or ID contains this text", show_all="Also show test, placeholder and disabled playlists (default: hidden)")
    async def playlists(self, interaction: discord.Interaction, search: Optional[str] = None, show_all: bool = False):
        await interaction.response.defer(ephemeral=False)
        if not self.store.playlists:
            await self.store.refresh()
        elif time.time() - self.store.updated_at > REFRESH_MINUTES * 60 * 2:
            await self.store.refresh()
        if not self.store.playlists:
            err = self.store.last_error or "unknown error"
            return await interaction.edit_original_response(content=f"❌ Couldn't load playlists from the website yet.\n`{err}`\nIt will keep retrying automatically.")
        view = PlaylistView(self.store, interaction.user.id, show_all=show_all, search=search)
        msg = await interaction.edit_original_response(embed=view.build_embed(), view=view)
        view.message = msg


async def setup(bot: commands.Bot):
    await bot.add_cog(LobbyBot(bot))
    await bot.add_cog(Playlists(bot))