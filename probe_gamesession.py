#!/usr/bin/env python3
"""Find the header the gamesession step (step 3) accepts.

Drives a small pool of accounts through the real EOS matchmaking flow until
they pair with each other, then replays the post-match session handshake
against one matched account while trying every candidate token and path id.

Usage:
    python3 probe_gamesession.py [--count 2] [--wait 120] [--account-id PREFIX]

Reads accounts.json and .env from this directory. Set EOS_BASIC_TOKEN and
optionally FIDDLER_PROXY in .env.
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
    CAPTURED_PLAYLIST,
    FORTNITE_GAME_UA,
    join_body,
    load_profile,
    _decode_jwt_payload,
    _extract_session_id,
    _find_session_key,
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
SUBREGIONS = os.getenv("MM_SUBREGIONS", "GB,FR,DE").strip() or "GB,FR,DE"

MM_BASE = "https://api.epicgames.dev/epic/matchmaking/v2"
GAME_BASE = "https://mcp-gc.live.fngw.ol.epicgames.com"
GAME_UA = FORTNITE_GAME_UA


def build_ssl_context():
    ctx = ssl.create_default_context()
    if FIDDLER_CA_CERT:
        cert_path = FIDDLER_CA_CERT
        if not os.path.isabs(cert_path):
            cert_path = os.path.join(BASE_DIR, cert_path)
        ctx.load_verify_locations(cafile=cert_path)
    return ctx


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


async def _json(session, method, url, headers, data=None):
    async with session.request(method, url, headers=headers, data=data,
                            proxy=PROXY, timeout=20) as r:
        try:
            body = await r.json(content_type=None)
        except Exception:
            body = await r.text()
        return r.status, body


async def queue_account(session, account, run):
    identity = await authenticate_account(
        session, account=account, basic_token=BASIC_TOKEN,
        deployment_id=DEPLOYMENT_ID, proxy=PROXY)
    ticket_id = os.urandom(16).hex()
    body = join_body(identity.product_user_id, run, BUILD_ID, VERSION,
                     SUBREGIONS, overrides=load_profile())
    url = f"{MM_BASE}/{DEPLOYMENT_ID}/ticket/join?ticketId={ticket_id}"
    status, payload = await _json(session, "POST", url, {
        "Authorization": f"Bearer {identity.access_token}",
        "Content-Type": "application/json",
    }, data=body)
    short = account["accountId"][:8]
    print(f"[queue] {short} join HTTP {status} ticket={ticket_id}")
    return identity, ticket_id, status


async def wait_match(session, identity, ticket_id, wait):
    headers = {"Authorization": f"Bearer {identity.access_token}"}
    url = f"{MM_BASE}/{DEPLOYMENT_ID}/ticket/{ticket_id}/heartbeat"
    for _ in range(int(wait)):
        status, payload = await _json(session, "PUT", url, headers)
        state = payload.get("ticketState") if isinstance(payload, dict) else None
        if state == "MATCH_ASSIGNED":
            detail = payload.get("terminalStateDetail") or {}
            decoded = _decode_jwt_payload(detail.get("payload"))
            return _extract_session_id(decoded), decoded
        if state in (None, "MATCHMAKING"):
            await asyncio.sleep(1)
            continue
        print(f"[heartbeat] state={state} payload={str(payload)[:200]}")
        return None, None
    return None, None


async def probe_variants(session, identity, epic_id, decoded):
    base = {"Accept": "*/*", "User-Agent": GAME_UA}
    sid = _extract_session_id(decoded)

    status, details = await _json(
        session, "GET", f"{GAME_BASE}/fortnite/api/matchmaking/session/{sid}",
        {**base, "Authorization": f"Bearer {identity.access_token}"})
    session_key = _find_session_key(details) if isinstance(details, dict) else None
    print(f"[step1] session details HTTP {status} "
          f"sessionKey={'found' if session_key else 'missing'}")

    status, account_info = await _json(
        session, "GET",
        f"{GAME_BASE}/fortnite/api/game/v2/matchmaking/account/"
        f"{epic_id}/session/{sid}",
        {**base, "Authorization": f"Bearer {identity.access_token}"})
    print(f"[step2] account session HTTP {status} body={str(account_info)[:200]}")
    server_id = epic_id
    step2_key = None
    if isinstance(account_info, dict):
        server_id = account_info.get("accountId") or epic_id
        step2_key = account_info.get("key")

    path_ids = [("epic accountId", epic_id)]
    if identity.product_user_id and identity.product_user_id != epic_id:
        path_ids.append(("EOS product_user_id", identity.product_user_id))

    tokens = [
        ("eos.access_token JWT", identity.access_token),
        ("epic id_token JWT", identity.epic_id_token),
        ("fortnite token opaque", identity.fortnite_access_token),
    ]
    if step2_key:
        tokens.append(("step2 session key", step2_key))
    if session_key:
        tokens.append(("step1 sessionKey", session_key))

    print("\n=== step 3: GET /gamesession/v2/account/{id}/token/{sid}?sessionKey= ===")
    winners = []
    for id_label, id_value in path_ids:
        url = (f"{GAME_BASE}/fortnite/api/gamesession/v2/account/"
               f"{id_value}/token/{sid}?sessionKey={session_key}")
        for label, token in tokens:
            for scheme in ("Bearer", "raw"):
                auth = f"Bearer {token}" if scheme == "Bearer" else token
                status, body = await _json(session, "GET", url,
                                           {**base, "Authorization": auth})
                flag = "  <== 200" if status == 200 else ""
                print(f"[{status:>3}] id={id_label:<18} {label:<22} "
                      f"{scheme:<6}{flag}")
                if status == 200:
                    winners.append((id_label, label, scheme, body))
                    print(f"        body={str(body)[:200]}")

    print("\n=== step 4: POST /matchmaking/session/{sid}/join ===")
    join_url = (f"{GAME_BASE}/fortnite/api/matchmaking/session/{sid}/join"
                f"?accountId={server_id}&sessionKey={session_key}")
    for label, token in tokens[:3]:
        status, body = await _json(session, "POST", join_url,
                                   {**base, "Authorization": f"Bearer {token}"},
                                   data=b"")
        print(f"[{status:>3}] {label}")

    if winners:
        print(f"\nWINNER: id={winners[0][0]} token={winners[0][1]} "
              f"scheme={winners[0][2]}")
        print("Set MM_GAME_AUTH accordingly (eos default; fortnite; session_key).")
    return winners


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=2)
    ap.add_argument("--wait", type=int, default=120)
    ap.add_argument("--account-id", default=None)
    args = ap.parse_args()

    if not BASIC_TOKEN:
        print("EOS_BASIC_TOKEN missing in .env")
        return 1
    accounts = load_accounts()
    if args.account_id:
        accounts = [a for a in accounts
                    if a["accountId"].startswith(args.account_id)]
    if len(accounts) < 2:
        print(f"need >=2 accounts, have {len(accounts)}")
        return 1
    picked = accounts[:args.count]

    run = SimpleNamespace(playlist=CAPTURED_PLAYLIST, region=REGION, subregion="")
    print(f"region={REGION} subregions={SUBREGIONS} "
          f"playlist={CAPTURED_PLAYLIST} proxy={PROXY}")

    timeout = aiohttp.ClientTimeout(total=600, connect=15)
    connector = aiohttp.TCPConnector(ssl=build_ssl_context())
    async with aiohttp.ClientSession(timeout=timeout,
                                     connector=connector) as session:
        queued = []
        for account in picked:
            try:
                identity, ticket, status = await queue_account(session, account, run)
            except Exception as exc:
                print(f"[queue] {account['accountId'][:8]} error {type(exc).__name__}: {exc}")
                continue
            if status == 200:
                queued.append((account, identity, ticket))
        if not queued:
            print("no tickets joined")
            return 1

        results = await asyncio.gather(*[
            wait_match(session, identity, ticket, args.wait)
            for _, identity, ticket in queued
        ])
        matched = [(q, r) for q, r in zip(queued, results) if r[0]]
        if not matched:
            print("no MATCH_ASSIGNED in window — try --count 2 on the duos playlist")
            return 1
        for (account, _, _), (sid, _d) in matched:
            print(f"[matched] {account['accountId'][:8]} session={sid}")

        account, identity, _ = matched[0][0]
        decoded = matched[0][1][1]
        await probe_variants(session, identity, account["accountId"], decoded)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
