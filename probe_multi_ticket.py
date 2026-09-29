#!/usr/bin/env python3
"""Probe: can ONE account hold multiple matchmaking tickets?

Fires N concurrent ticket/join requests for the SAME account (distinct
ticketIds), prints each response, then heartbeats each ticket that was
accepted to see how many are actually live.

Usage:
    python3 probe_multi_ticket.py --count 20
    python3 probe_multi_ticket.py --count 20 --playlist playlist_nobuildsolo --region EU
    python3 probe_multi_ticket.py --count 20 --account <accountId>

Leave the tickets open for a few seconds so a second client can see whether
the account shows up once or many times in the queue.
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
    EOSHTTPError,
    EOS_MATCHMAKING_UA,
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
SUBREGIONS = os.getenv("MM_SUBREGIONS",
                       "GB,FR,DE,IL,VA,OH,IA,BAH,TX,MX,NCAL,OR,SAO,TOK,MUM,SYD")

MM_BASE = "https://api.epicgames.dev/epic/matchmaking/v2"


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


async def fire_join(session, headers, body, ticket_id, results, index):
    try:
        payload = await _request(
            _cog(session), "POST",
            f"{MM_BASE}/{DEPLOYMENT_ID}/ticket/join?ticketId={ticket_id}",
            headers=headers, data=body, proxy=PROXY)
        results[index] = ("ok", ticket_id, payload)
        print(f"[{index:02d}] JOIN 200 ticket={ticket_id[:12]}... "
              f"resp={json.dumps(payload)[:120]}")
    except EOSHTTPError as exc:
        results[index] = ("err", ticket_id, exc)
        print(f"[{index:02d}] JOIN {exc.status} ticket={ticket_id[:12]}... "
              f"code={exc.error_code} | {str(exc.error_message)[:90]}")
    except Exception as exc:
        results[index] = ("exc", ticket_id, exc)
        print(f"[{index:02d}] JOIN EXC {type(exc).__name__}: {exc}")


async def heartbeat(session, headers, ticket_id):
    try:
        result = await _request(
            _cog(session), "PUT",
            f"{MM_BASE}/{DEPLOYMENT_ID}/ticket/{ticket_id}/heartbeat",
            headers=headers, data=None, proxy=PROXY)
        state = result.get("ticketState") if isinstance(result, dict) else None
        return f"200 {state}"
    except EOSHTTPError as exc:
        return f"{exc.status} {exc.error_code}"
    except Exception as exc:
        return type(exc).__name__


async def close_ticket(session, headers, ticket_id):
    try:
        await _request(
            _cog(session), "DELETE",
            f"{MM_BASE}/{DEPLOYMENT_ID}/ticket/{ticket_id}/close",
            headers=headers, data=None, proxy=PROXY,
            allow_read_empty=True, ok_statuses=(200, 204, 404))
    except Exception:
        pass


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--account", default=None,
                    help="accountId to use (default: first in accounts.json)")
    ap.add_argument("--playlist", default="playlist_nobuildsolo")
    ap.add_argument("--region", default="EU")
    ap.add_argument("--wait", type=int, default=15,
                    help="seconds to wait before heartbeating")
    args = ap.parse_args()

    if not BASIC_TOKEN:
        print("EOS_BASIC_TOKEN missing in .env")
        return 1
    accounts = load_accounts()
    if args.account:
        accounts = [a for a in accounts if a["accountId"] == args.account]
    if not accounts:
        print("no matching account found")
        return 1
    account = accounts[0]
    short = account["accountId"][:8]
    print(f"Using account {short} ({account['accountId']}), "
          f"firing {args.count} concurrent tickets on {args.playlist}/{args.region}")

    timeout = aiohttp.ClientTimeout(total=120, connect=15)
    connector = aiohttp.TCPConnector(ssl=build_ssl_context())
    async with aiohttp.ClientSession(timeout=timeout,
                                     connector=connector) as session:
        identity = await authenticate_account(
            session, account=account, basic_token=BASIC_TOKEN,
            deployment_id=DEPLOYMENT_ID, proxy=PROXY)
        headers = {"Authorization": f"Bearer {identity.access_token}",
                   "Content-Type": "application/json"}
        if EOS_MATCHMAKING_UA:
            headers["User-Agent"] = EOS_MATCHMAKING_UA

        run = SimpleNamespace(playlist=args.playlist, region=args.region,
                              subregion="")
        body = join_body(identity.product_user_id, run, BUILD_ID, VERSION,
                         SUBREGIONS, overrides=load_profile())

        results = [None] * args.count
        await asyncio.gather(*[
            fire_join(session, headers, body, os.urandom(16).hex(),
                      results, i)
            for i in range(args.count)
        ])

        ok = [r for r in results if r and r[0] == "ok"]
        err = [r for r in results if r and r[0] == "err"]
        print(f"\naccepted={len(ok)} rejected={len(err)}")

        if ok:
            print(f"waiting {args.wait}s, then heartbeating the accepted tickets...")
            await asyncio.sleep(args.wait)
            states = await asyncio.gather(*[
                heartbeat(session, headers, r[1]) for r in ok
            ])
            live = sum(1 for s in states if s.startswith("200"))
            for r, s in zip(ok, states):
                print(f"   ticket={r[1][:12]}... heartbeat={s}")
            print(f"\nlive tickets after {args.wait}s = {live} / {len(ok)}")

        for r in ok:
            await close_ticket(session, headers, r[1])
        print("closed.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
