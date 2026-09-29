#!/usr/bin/env python3
"""Sweep matchmaking playlists.

Queues a small pool of accounts per LinkCode, reports whether the playlist
matches, the resulting session id, and the session's attributes / player
counts. Lets you inject arbitrary extra attributes to probe guesses.

NOTE: AI bots are added by the game server AFTER matchmaking and never show up
in matchmaking session data. This cannot detect AI fill. Ground truth for AI
density is watching a real client in the match.

Usage:
    python3 sweep_playlists.py --playlists playlist_a,playlist_b --count 4
    python3 sweep_playlists.py --playlists playlist_a \
        --attr /Fortnite.com/Matchmaking:PrivateMMS=true
"""

import argparse
import asyncio
import json
import os
import ssl
import sys
from types import SimpleNamespace

import aiohttp
from dotenv import load_dotenv

from eos_auth import authenticate_account
from eos_queue import (
    FORTNITE_GAME_UA,
    EOSHTTPError,
    _decode_jwt_payload,
    _extract_session_id,
    _find_session_key,
    _request,
    join_body,
    load_profile,
)

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")

DEPLOYMENT_ID = os.getenv("EOS_DEPLOYMENT_ID", "62a9473a2dca46b29ccf17577fcf42d7")
BASIC_TOKEN = os.getenv("EOS_BASIC_TOKEN", "").strip()
PROXY = os.getenv("FIDDLER_PROXY", "").strip() or None
FIDDLER_CA_CERT = os.getenv("FIDDLER_CA_CERT", "").strip()
BUILD_ID = os.getenv("FORTNITE_BUILD_ID", "57379872").strip() or "57379872"
VERSION = os.getenv("FORTNITE_PLAYLIST_VERSION", "1").strip() or "1"
REGION = os.getenv("DEFAULT_REGION", "ASIA").strip().upper() or "ASIA"
SUBREGIONS = os.getenv("MM_SUBREGIONS",
                       "GB,FR,DE,IL,VA,OH,IA,BAH,TX,MX,NCAL,OR,SAO,TOK,MUM,SYD")

MM_BASE = "https://api.epicgames.dev/epic/matchmaking/v2"
GAME_BASE = "https://mcp-gc.live.fngw.ol.epicgames.com"

DEFAULT_PLAYLISTS = [
    "playlist_habanero_sunflower_squads",
    "playlist_habanero_nobuild_sunflower_duos",
    "playlist_sunflowernobuildsquad",
    "playlist_nobuildsolo",
    "playlist_nobuildduo",
    "playlist_defaultsolo",
]


def build_ssl_context():
    ctx = ssl.create_default_context()
    if FIDDLER_CA_CERT:
        path = FIDDLER_CA_CERT
        if not os.path.isabs(path):
            path = os.path.join(BASE_DIR, path)
        ctx.load_verify_locations(cafile=path)
    return ctx


def _cog(session):
    return SimpleNamespace(http=session)


def load_accounts():
    with open(ACCOUNTS_FILE, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    rows = data.get("accounts", data if isinstance(data, list) else [])
    out = []
    for row in rows:
        if isinstance(row, dict) and row.get("accountId") and row.get("secret"):
            out.append({"accountId": row["accountId"],
                        "deviceId": row.get("deviceId", ""),
                        "secret": row["secret"]})
    return out


async def one(session, account, run, extra):
    identity = await authenticate_account(
        session, account=account, basic_token=BASIC_TOKEN,
        deployment_id=DEPLOYMENT_ID, proxy=PROXY)
    headers = {"Authorization": f"Bearer {identity.access_token}",
               "Content-Type": "application/json"}
    if FORTNITE_GAME_UA:
        headers["User-Agent"] = FORTNITE_GAME_UA
    body = join_body(identity.product_user_id, run, BUILD_ID, VERSION,
                     SUBREGIONS, overrides=load_profile())
    if extra:
        parsed = json.loads(body)
        parsed["attributes"].update(extra)
        body = json.dumps(parsed, separators=(",", ":"))
    ticket_id = os.urandom(16).hex()
    await _request(_cog(session), "POST", f"{MM_BASE}/{DEPLOYMENT_ID}/ticket/join"
                   f"?ticketId={ticket_id}", headers=headers, data=body,
                   proxy=PROXY)
    return identity, headers, ticket_id


async def wait_match(session, headers, ticket_id, wait):
    for _ in range(int(wait)):
        try:
            result = await _request(
                _cog(session), "PUT", f"{MM_BASE}/{DEPLOYMENT_ID}/ticket/"
                f"{ticket_id}/heartbeat", headers=headers, data=None,
                proxy=PROXY)
        except EOSHTTPError:
            return None
        state = result.get("ticketState") if isinstance(result, dict) else None
        if state == "MATCH_ASSIGNED":
            detail = result.get("terminalStateDetail") or {}
            return _decode_jwt_payload(detail.get("payload"))
        if state not in (None, "MATCHMAKING"):
            return None
        await asyncio.sleep(1)
    return None


async def session_meta(session, headers, sid):
    try:
        body = await _request(
            _cog(session), "GET",
            f"{GAME_BASE}/fortnite/api/matchmaking/session/{sid}",
            headers=headers, data=None, proxy=PROXY)
    except EOSHTTPError as exc:
        return {"error": exc.summary()}
    if not isinstance(body, dict):
        return {}
    attrs = body.get("attributes") or {}
    return {
        "id": body.get("id"),
        "serverAddress": body.get("serverAddress"),
        "maxPublic": body.get("maxPublicPlayers"),
        "openPublic": body.get("openPublicPlayers"),
        "publicPlayers": len(body.get("publicPlayers") or []),
        "privatePlayers": len(body.get("privatePlayers") or []),
        "attrKeys": sorted(attrs),
        "sessionKey": "yes" if _find_session_key(body) else "no",
    }


async def sweep_playlist(session, accounts, playlist, count, wait, extra):
    run = SimpleNamespace(playlist=playlist, region=REGION, subregion="")
    queued = []
    for account in accounts[:count]:
        try:
            identity, headers, ticket_id = await one(session, account, run, extra)
            queued.append((account, headers, ticket_id))
        except Exception as exc:
            print(f"  join error {account['accountId'][:8]}: "
                  f"{type(exc).__name__}")
    results = await asyncio.gather(*[
        wait_match(session, headers, ticket_id, wait)
        for _, headers, ticket_id in queued
    ])
    matched = [(q, r) for q, r in zip(queued, results) if r]
    sessions = []
    for (_acct, headers, _tid), decoded in matched:
        sid = _extract_session_id(decoded)
        if sid and sid not in sessions:
            sessions.append(sid)
    print(f"[{playlist}] joined={len(queued)} matched={len(matched)} "
          f"sessions={len(sessions)}")
    if sessions:
        _acct, headers, _tid = matched[0][0]
        for sid in sessions[:3]:
            meta = await session_meta(session, headers, sid)
            print(f"   session {sid}: {json.dumps(meta)[:400]}")
    # release
    for _acct, headers, ticket_id in queued:
        try:
            await _request(_cog(session), "DELETE", f"{MM_BASE}/{DEPLOYMENT_ID}/"
                           f"ticket/{ticket_id}/close", headers=headers,
                           data=None, proxy=PROXY, allow_read_empty=True,
                           ok_statuses=(200, 204, 404))
        except Exception:
            pass


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--playlists", default=",".join(DEFAULT_PLAYLISTS))
    ap.add_argument("--count", type=int, default=4)
    ap.add_argument("--wait", type=int, default=45)
    ap.add_argument("--attr", action="append", default=[],
                    help="extra attribute key=value (repeatable)")
    args = ap.parse_args()

    if not BASIC_TOKEN:
        print("EOS_BASIC_TOKEN missing in .env")
        return 1
    accounts = load_accounts()
    if len(accounts) < args.count:
        print(f"need {args.count} accounts, have {len(accounts)}")
        return 1

    extra = {}
    for item in args.attr:
        if "=" in item:
            k, v = item.split("=", 1)
            extra[k] = v

    playlists = [p.strip() for p in args.playlists.split(",") if p.strip()]
    timeout = aiohttp.ClientTimeout(total=600, connect=15)
    connector = aiohttp.TCPConnector(ssl=build_ssl_context())
    async with aiohttp.ClientSession(timeout=timeout,
                                     connector=connector) as session:
        for playlist in playlists:
            try:
                await sweep_playlist(session, accounts, playlist,
                                     args.count, args.wait, extra)
            except Exception as exc:
                print(f"[{playlist}] error {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
