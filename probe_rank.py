#!/usr/bin/env python3
"""Locate where a Fortnite account's ranked MMR/division lives.

Reads the account's MCP profiles (athena, common_core) and dumps every
stat-looking key, flagging anything rank/mmr/skill/rating/division-shaped.
If the rank is only in a server-side stats service, nothing here will match —
which tells us there is no client-writable rank path.

Usage:
    python3 probe_rank.py [--index 0] [--limit 1]
"""

import argparse
import asyncio
import json
import os
import ssl
import sys

import aiohttp
from dotenv import load_dotenv

from eos_auth import authenticate_account

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")

DEPLOYMENT_ID = os.getenv("EOS_DEPLOYMENT_ID", "62a9473a2dca46b29ccf17577fcf42d7")
BASIC_TOKEN = os.getenv("EOS_BASIC_TOKEN", "").strip()
PROXY = os.getenv("FIDDLER_PROXY", "").strip() or None
FIDDLER_CA_CERT = os.getenv("FIDDLER_CA_CERT", "").strip()
MCP_BASE = "https://mcp-gc.live.fngw.ol.epicgames.com"
UA = ("Fortnite/++Fortnite+Release-42.20-CL-57985559 "
      "Windows/10.0.19041.1.768.64bit")

NEEDLES = ("rank", "mmr", "skill", "rating", "elo", "division", "tier",
           "placement", "arena", "hype")

PROFILES = ["athena", "common_core", "common_public", "creative",
            "collections", "inventory", "privacy", "theater0", "profile0"]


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
                        "secret": row["secret"],
                        "accountName": row.get("accountName", "")})
    return out


def scan(obj, path=""):
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            here = f"{path}/{k}"
            if any(n in kl for n in NEEDLES):
                hits.append((here, v))
            hits += scan(v, here)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            hits += scan(v, f"{path}[{i}]")
    return hits


async def call(session, url, token):
    headers = {"Authorization": f"Bearer {token}", "Accept": "*/*",
               "Content-Type": "application/json", "User-Agent": UA}
    async with session.post(url, headers=headers, data=b"{}", proxy=PROXY,
                            timeout=25) as r:
        try:
            body = await r.json(content_type=None)
        except Exception:
            body = await r.text()
        return r.status, body


async def probe(session, account):
    identity = await authenticate_account(
        session, account=account, basic_token=BASIC_TOKEN,
        deployment_id=DEPLOYMENT_ID, proxy=PROXY)
    acct = account["accountId"]
    name = account.get("accountName") or acct[:8]
    print(f"\n=== {name} ({acct[:8]}) ===")

    tokens = [("epic", identity.fortnite_access_token),
              ("eos", identity.access_token)]
    for profile in PROFILES:
        for label, token in tokens:
            if not token:
                continue
            url = (f"{MCP_BASE}/fortnite/api/game/v2/profile/{acct}/client/"
                   f"QueryProfile?profileId={profile}&rvn=-1")
            status, body = await call(session, url, token)
            if status != 200 or not isinstance(body, dict):
                code = None
                if isinstance(body, dict):
                    code = body.get("errorCode")
                print(f"[{profile}] HTTP {status} {code or ''}")
                break
            try:
                prof = body["profileChanges"][0]["profile"]
            except Exception:
                prof = {}
            attrs = (prof.get("stats") or {}).get("attributes") or {}
            print(f"[{profile}] HTTP 200  stats.attributes="
                  f"{len(attrs) if isinstance(attrs, dict) else 0}")
            if isinstance(attrs, dict):
                print(f"   keys: {', '.join(sorted(attrs))}")
                for k, v in attrs.items():
                    if any(n in str(k).lower() for n in NEEDLES):
                        print(f"   * {k} = {str(v)[:140]}")
            nested = scan(attrs)
            for key, value in nested:
                print(f"   ~ {key} = {str(value)[:120]}")
            break


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", type=int, default=0)
    ap.add_argument("--limit", type=int, default=1)
    args = ap.parse_args()

    if not BASIC_TOKEN:
        print("EOS_BASIC_TOKEN missing in .env")
        return 1
    accounts = load_accounts()
    if not accounts:
        print("no accounts")
        return 1
    picked = accounts[args.index:args.index + args.limit]

    timeout = aiohttp.ClientTimeout(total=120, connect=15)
    connector = aiohttp.TCPConnector(ssl=build_ssl_context())
    async with aiohttp.ClientSession(timeout=timeout,
                                     connector=connector) as session:
        for account in picked:
            try:
                await probe(session, account)
            except Exception as exc:
                print(f"  error: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
