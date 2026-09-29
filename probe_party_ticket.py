#!/usr/bin/env python3
"""Probe HOW a party must be represented in EOS v2 tickets.

Solo tickets match (see sweep_playlists.py). This probe isolates which party
field breaks matching by submitting the same four accounts in several shapes:

  solo          4 tickets, partyMembers=[self], distinct SocialPartyId  (control)
  shared-id     4 tickets, partyMembers=[self], one shared SocialPartyId
  roster-all    4 tickets, partyMembers=[all 4], one shared SocialPartyId
                (the current bot default)
  leader-only   1 ticket,  partyMembers=[all 4], one shared SocialPartyId
  others-only   4 tickets, partyMembers=[the other 3], one shared SocialPartyId

Prints joined/matched/reap-age per variant. Never prints tokens.
"""
import argparse
import asyncio
import json
import os
import secrets
import ssl
import sys
import time
from types import SimpleNamespace

import aiohttp
from dotenv import load_dotenv

from eos_auth import authenticate_account
from eos_queue import (
    EOS_MATCHMAKING_UA,
    EOSHTTPError,
    PREFIX,
    _decode_jwt_payload,
    _extract_session_id,
    _request,
    join_body,
    load_profile,
)

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
DEPLOYMENT_ID = os.getenv("EOS_DEPLOYMENT_ID", "62a9473a2dca46b29ccf17577fcf42d7")
BASIC_TOKEN = os.getenv("EOS_BASIC_TOKEN", "").strip()
PROXY = os.getenv("FIDDLER_PROXY", "").strip() or None
CA_CERT = os.getenv("FIDDLER_CA_CERT", "").strip()
BUILD_ID = os.getenv("FORTNITE_BUILD_ID", "57379872").strip() or "57379872"
VERSION = os.getenv("FORTNITE_PLAYLIST_VERSION", "1").strip() or "1"
REGION = os.getenv("DEFAULT_REGION", "EU").strip().upper() or "EU"
SUBREGIONS = os.getenv(
    "MM_SUBREGIONS",
    "GB,FR,DE,IL,VA,OH,IA,BAH,TX,MX,NCAL,OR,SAO,TOK,MUM,SYD")


def build_ssl_context():
    ctx = ssl.create_default_context()
    if CA_CERT:
        path = CA_CERT if os.path.isabs(CA_CERT) else os.path.join(BASE_DIR, CA_CERT)
        ctx.load_verify_locations(cafile=path)
    return ctx


def load_accounts():
    with open(ACCOUNTS_FILE, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    rows = data.get("accounts", data if isinstance(data, list) else [])
    return [{"accountId": r["accountId"], "deviceId": r.get("deviceId", ""),
             "secret": r["secret"]} for r in rows
            if isinstance(r, dict) and r.get("accountId") and r.get("secret")]


def _cog(session):
    return SimpleNamespace(http=session)


def build_body(identity, roster, party_id, run):
    parsed = json.loads(join_body(identity.product_user_id, run, BUILD_ID,
                                  VERSION, SUBREGIONS, overrides=load_profile()))
    parsed["playerId"] = identity.product_user_id
    parsed["partyMembers"] = list(roster)
    parsed["attributes"][PREFIX + "SocialPartyId"] = party_id
    return json.dumps(parsed, separators=(",", ":"))


async def run_variant(session, accounts, identities, variant, playlist, wait):
    run = SimpleNamespace(playlist=playlist, region=REGION, subregion="")
    puids = [i.product_user_id for i in identities]
    shared = secrets.token_hex(16)
    plan = []  # (owner_index, roster)
    if variant == "solo":
        plan = [(i, [puids[i]]) for i in range(4)]
        ids = [secrets.token_hex(16) for _ in range(4)]
    elif variant == "shared-id":
        plan = [(i, [puids[i]]) for i in range(4)]
        ids = [shared] * 4
    elif variant == "roster-all":
        plan = [(i, puids) for i in range(4)]
        ids = [shared] * 4
    elif variant == "roster-all-distinct":
        plan = [(i, puids) for i in range(4)]
        ids = [secrets.token_hex(16) for _ in range(4)]
    elif variant == "leader-roster-plus-solo":
        plan = [(0, puids)] + [(i, [puids[i]]) for i in range(1, 4)]
        ids = [shared] * 4
    elif variant == "leader-only":
        plan = [(0, puids)]
        ids = [shared]
    elif variant == "others-only":
        plan = [(i, [p for j, p in enumerate(puids) if j != i]) for i in range(4)]
        ids = [shared] * 4
    else:
        raise ValueError(variant)

    tickets = []
    for (owner, roster), party_id in zip(plan, ids):
        body = build_body(identities[owner], roster, party_id, run)
        headers = {"Authorization": f"Bearer {identities[owner].access_token}",
                   "Content-Type": "application/json"}
        if EOS_MATCHMAKING_UA:
            headers["User-Agent"] = EOS_MATCHMAKING_UA
        tickets.append({"owner": owner, "headers": headers, "body": body,
                        "ticketId": None, "joined": False, "created": None,
                        "matched": False, "reap_age": None, "session": None,
                        "error": None})
    base = (f"https://api.epicgames.dev/epic/matchmaking/v2/"
            f"{DEPLOYMENT_ID}/ticket")
    for entry in tickets:
        ticket_id = os.urandom(16).hex()
        entry["ticketId"] = ticket_id
        try:
            await _request(_cog(session), "POST",
                           f"{base}/join?ticketId={ticket_id}",
                           headers=entry["headers"], data=entry["body"],
                           proxy=PROXY)
            entry["joined"] = True
            entry["created"] = time.monotonic()
        except EOSHTTPError as exc:
            print(f"  [{variant}] join {exc.summary()}")
        except Exception as exc:
            print(f"  [{variant}] join error {type(exc).__name__}")

    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        pending = [e for e in tickets if e["joined"] and not e["matched"]
                   and e["reap_age"] is None]
        if not pending:
            break
        for entry in pending:
            try:
                result = await _request(
                    _cog(session), "PUT",
                    f"{base}/{entry['ticketId']}/heartbeat",
                    headers=entry["headers"], data=None, proxy=PROXY)
            except EOSHTTPError as exc:
                entry["error"] = f"{exc.status}:{exc.error_code}"
                if exc.status == 404:
                    entry["reap_age"] = time.monotonic() - entry["created"]
                continue
            state = result.get("ticketState") if isinstance(result, dict) else None
            if state == "MATCH_ASSIGNED":
                entry["matched"] = True
                entry["reap_age"] = None
                detail = result.get("terminalStateDetail") or {}
                decoded = _decode_jwt_payload(detail.get("payload"))
                entry["session"] = _extract_session_id(decoded)
        await asyncio.sleep(2)

    joined = sum(1 for e in tickets if e["joined"])
    matched = sum(1 for e in tickets if e["matched"])
    reaps = [f"{e['reap_age']:.0f}s" for e in tickets if e["reap_age"]]
    sessions = {e["session"] for e in tickets if e["matched"] and e["session"]}
    errors = [e["error"] for e in tickets if e["error"] and not e["reap_age"]]
    print(f"[{variant}] tickets={len(tickets)} joined={joined} matched={matched} "
          f"sessions={len(sessions)} reaped_ages={reaps} errors={errors[:3]}")
    for entry in tickets:
        if entry["owner"] is not None and (entry["matched"] or entry["reap_age"]):
            print(f"    owner={identities[entry['owner']].product_user_id[:8]} "
                  f"matched={entry['matched']} session={entry['session']} "
                  f"reap_age={entry['reap_age']}")
    for entry in tickets:
        if not entry["joined"]:
            continue
        try:
            await _request(_cog(session), "DELETE",
                           f"{base}/{entry['ticketId']}/close",
                           headers=entry["headers"], data=None, proxy=PROXY,
                           allow_read_empty=True, ok_statuses=(200, 204, 404))
        except Exception:
            pass
    return matched


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--playlist", default="playlist_sunflowersquad")
    ap.add_argument("--variants",
                    default="solo,shared-id,roster-all,leader-only,others-only")
    ap.add_argument("--wait", type=int, default=75)
    ap.add_argument("--leader-prefix", default="",
                    help="accountId prefix to always place first (the real leader)")
    args = ap.parse_args()

    if not BASIC_TOKEN:
        print("EOS_BASIC_TOKEN missing in .env")
        return 1

    variants = [v.strip() for v in args.variants.split(",") if v.strip()]
    all_accounts = load_accounts()
    leader = None
    if args.leader_prefix:
        leader = next((a for a in all_accounts
                       if a["accountId"].startswith(args.leader_prefix)), None)
        if leader is None:
            print(f"no account starts with {args.leader_prefix}")
            return 1
    pool = [a for a in all_accounts if a is not leader]
    needed = 3 * len(variants) if leader else 4 * len(variants)
    if len(pool) < needed:
        print(f"need {needed} non-leader accounts, have {len(pool)}")
        return 1

    timeout = aiohttp.ClientTimeout(total=240, connect=15)
    connector = aiohttp.TCPConnector(ssl=build_ssl_context())
    async with aiohttp.ClientSession(timeout=timeout,
                                     connector=connector) as session:
        print(f"playlist={args.playlist} region={REGION} variants={variants} "
              f"leader={leader['accountId'][:8] if leader else '-'}")
        for index, variant in enumerate(variants):
            if leader:
                accounts = [leader] + pool[index * 3:index * 3 + 3]
            else:
                accounts = all_accounts[index * 4:index * 4 + 4]
            try:
                identities = [await authenticate_account(
                    session, account=a, basic_token=BASIC_TOKEN,
                    deployment_id=DEPLOYMENT_ID, proxy=PROXY)
                    for a in accounts]
                await run_variant(session, accounts, identities, variant,
                                  args.playlist, args.wait)
            except Exception as exc:
                print(f"[{variant}] error {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
