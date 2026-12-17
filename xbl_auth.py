#!/usr/bin/env python3
"""Xbox Live -> eat:xbl EOS identity via GDK refresh-token chain.

Proven path (Fiddler capture 2026-12-17, row 102):
  The MS Store Fortnite client (WindowsMSG build) authenticates at the Epic
  account endpoint with grant_type=external_auth, external_auth_type=xbl_xtoken,
  and a GDK-minted XSTS token (JWE, RSA-OAEP+A128CBC-HS256).  The session
  carries eat:xbl in every token minted from it.

  The GDK XSTS cannot be replicated externally (the relying party is title-
  gated), but the REFRESH TOKEN from that session can be rolled indefinitely:
  each refresh at the v2 endpoint returns a new refresh_token (48 h), an
  access_token usable as a Fortnite bearer, and an id_token carrying eat:xbl.

  The id_token feeds the existing EOS Connect exchange (epicgames_id_token),
  producing an EOS access_token whose account claim includes eat:xbl.  The
  matchmaker reads this claim and places the ticket in the Xbox crossplay pool.

Bootstrap (one time, from Fiddler):
    .venv/bin/python xbl_auth.py --bootstrap "<refresh_token from row 102>"

Ongoing (called by lobby_bot.py):
    xbl_refresh_to_eos(http) -> EOSIdentity with eat:xbl
"""
import argparse
import asyncio
import base64
import datetime
import json
import os
import sys

import aiohttp
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

ACCOUNT_BASE = "https://account-public-service-prod.ol.epicgames.com"
EOS_CONNECT_URL = "https://api.epicgames.dev/auth/v1/oauth/token"
# [capture 2026-12-17 row 102 | build 44.10-CL-61568780-WindowsMSG | confirmed live]
# client_id 333b4d57b3584426a5e67aa37ecb33bd — the EOS SDK Fortnite client the
# GDK build authenticates with.  The refresh_token is bound to this client.
EOS_BASIC_TOKEN = os.getenv(
    "EOS_BASIC_TOKEN",
    "MzMzYjRkNTdiMzU4NDQyNmE1ZTY3YWEzN2VjYjMzYmQ6NDU3Nzk0MTMtMjVmMC00ZWM4LTk3MWUtZjhhMzE4MzM5YjMx",
).strip()
# [capture 2026-12-17 | matchmaking ticket + token | confirmed live]
EOS_DEPLOYMENT_ID = os.getenv("EOS_DEPLOYMENT_ID", "62a9473a2dca46b29ccf17577fcf42d7").strip()
EPIC_OAUTH_V2 = "https://api.epicgames.dev/epic/oauth/v2/token"

USER_AGENT = os.getenv(
    "FORTNITE_USER_AGENT",
    "Fortnite/++Fortnite+Release-44.10-CL-61568780 Windows/10.0.26100.10068.64bit",
).strip()

XBL_REFRESH_FILE = os.path.join(BASE_DIR, "xbl_refresh.json")


class XblError(RuntimeError):
    pass


# ---- refresh-token storage (multi-account) ---------------------------------

def _load_store():
    """Load the full xbl_refresh.json store.  Returns dict with 'accounts' key."""
    if not os.path.exists(XBL_REFRESH_FILE):
        return {"accounts": {}}
    with open(XBL_REFRESH_FILE) as f:
        data = json.load(f)
    if "accounts" in data and isinstance(data["accounts"], dict):
        return data
    if "account_id" in data and "refresh_token" in data:
        return {"accounts": {data["account_id"]: {
            "refresh_token": data["refresh_token"],
            "display_name": data.get("display_name", ""),
            "updated_at": data.get("updated_at", ""),
        }}}
    return {"accounts": {}}


def _save_store(store):
    """Atomic write of the full store."""
    tmp = XBL_REFRESH_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(store, f, indent=2)
        f.write("\n")
    os.replace(tmp, XBL_REFRESH_FILE)


def load_xbl_refresh(account_id=None):
    """Load one account's data.  None -> first account.  Returns dict or None."""
    store = _load_store()
    accts = store.get("accounts", {})
    if not accts:
        return None
    if account_id:
        entry = accts.get(account_id)
        if not entry:
            return None
        return {"account_id": account_id, **entry}
    first_id = next(iter(accts))
    return {"account_id": first_id, **accts[first_id]}


def save_xbl_refresh(account_id, refresh_token, display_name=None):
    """Persist one account's refresh token into the multi-account store."""
    store = _load_store()
    existing = store["accounts"].get(account_id, {})
    store["accounts"][account_id] = {
        "refresh_token": refresh_token,
        "display_name": display_name or existing.get("display_name", ""),
        "updated_at": datetime.datetime.now(datetime.timezone.utc)
                      .strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _save_store(store)


def list_xbl_accounts():
    """Return list of dicts compatible with accounts.json format."""
    store = _load_store()
    out = []
    for acct_id, entry in store["accounts"].items():
        out.append({
            "accountId": acct_id,
            "accountName": entry.get("display_name", acct_id[:8]),
            "xbl_refresh": True,
        })
    return out


# ---- JWT decode (no verification) ------------------------------------------

def _decode_jwt_claims(token):
    """Decode a JWT's payload (no signature check)."""
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    seg = parts[1]
    seg += "=" * (-len(seg) % 4)
    return json.loads(base64.urlsafe_b64decode(seg))


def eat_claim(token):
    """Return the account claim dict from an EOS or Epic token."""
    try:
        claims = _decode_jwt_claims(token)
        return claims.get("account") or {k: claims[k] for k in ("eat", "eam", "eaid", "eaenv") if k in claims}
    except Exception as exc:
        return {"decode_error": str(exc)}


# ---- v2 refresh (the core call) --------------------------------------------

async def _v2_refresh(http, refresh_token, basic_token, *, proxy=None):
    """Refresh at the Epic v2 endpoint.  Returns the full response body.

    Includes access_token, refresh_token, id_token (openid), account_id.
    """
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": "basic_profile friends_list presence openid",
        "deployment_id": EOS_DEPLOYMENT_ID,
    }
    headers = {
        "Authorization": f"Basic {basic_token}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": USER_AGENT,
    }
    async with http.post(EPIC_OAUTH_V2, data=form, headers=headers, proxy=proxy) as r:
        body = json.loads(await r.text())
        if r.status != 200:
            raise XblError(f"v2 refresh HTTP {r.status}: {body.get('errorCode') or body}")
        return body


ACCOUNT_EXCHANGE_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/oauth/exchange"
ACCOUNT_OAUTH_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/oauth/token"
FORTNITE_BASIC_TOKEN = os.getenv("FORTNITE_BASIC_TOKEN",
    "M2Y2OWU1NmM3NjQ5NDkyYzhjYzI5ZjFhZjA4YThhMTI6"
    "YjUxZWU5Y2IxMjIzNGY1MGE2OWVmYTY3ZWY1MzgxMmU=")


async def _v2_to_fortnite_bearer(http, v2_access_token, *, proxy=None):
    """Exchange a v2 account access_token for an eg1~ Fortnite bearer."""
    try:
        async with http.get(ACCOUNT_EXCHANGE_URL, headers={
            "Authorization": f"Bearer {v2_access_token}",
        }, proxy=proxy) as r:
            eb = await r.json(content_type=None)
            if r.status != 200:
                print(f"[XBL] exchange code failed: {eb}")
                return None
            code = eb.get("code")
            if not code:
                return None

        async with http.post(ACCOUNT_OAUTH_URL, data={
            "grant_type": "exchange_code",
            "exchange_code": code,
        }, headers={
            "Authorization": f"Basic {FORTNITE_BASIC_TOKEN}",
            "Content-Type": "application/x-www-form-urlencoded",
        }, proxy=proxy) as r:
            tb = await r.json(content_type=None)
            if r.status != 200:
                print(f"[XBL] fortnite bearer exchange failed: {tb}")
                return None
            token = tb.get("access_token", "")
            print(f"[XBL] fortnite bearer obtained: eg1={'yes' if token.startswith('eg1~') else 'no'} len={len(token)}")
            return token
    except Exception as exc:
        print(f"[XBL] _v2_to_fortnite_bearer error: {exc}")
        return None


# ---- public API for lobby_bot -----------------------------------------------

async def xbl_refresh_to_eos(http, *, account_id=None, proxy=None):
    """Full chain: stored refresh_token -> EOSIdentity with eat:xbl.

    account_id selects which stored account to refresh.  None -> first.
    """
    from eos_auth import exchange_epic_id_token, EOSIdentity

    stored = load_xbl_refresh(account_id)
    if not stored or not stored.get("refresh_token"):
        who = account_id[:8] if account_id else "any"
        raise XblError(f"no XBL refresh token for {who} — run: "
                       ".venv/bin/python xbl_auth.py --bootstrap '<token>'")

    body = await _v2_refresh(http, stored["refresh_token"], EOS_BASIC_TOKEN,
                             proxy=proxy)

    id_token = body.get("id_token")
    if not id_token:
        raise XblError("v2 refresh returned no id_token")

    new_refresh = body.get("refresh_token")
    account_id = body.get("account_id") or stored.get("account_id", "")
    claims = _decode_jwt_claims(id_token)
    dn = claims.get("dn") or claims.get("eadn") or stored.get("display_name", "")
    if new_refresh:
        save_xbl_refresh(account_id, new_refresh, display_name=dn)
    if claims.get("eat") != "xbl":
        raise XblError(f"id_token missing eat:xbl (got eat={claims.get('eat')!r})")

    eos = await exchange_epic_id_token(
        http, epic_id_token=id_token, basic_token=EOS_BASIC_TOKEN,
        deployment_id=EOS_DEPLOYMENT_ID, proxy=proxy)

    v2_access = body.get("access_token", "")
    fortnite_bearer = await _v2_to_fortnite_bearer(http, v2_access, proxy=proxy)

    return EOSIdentity(
        access_token=eos.access_token,
        product_user_id=eos.product_user_id,
        expires_in=eos.expires_in,
        fortnite_access_token=fortnite_bearer or v2_access,
        epic_id_token=id_token,
    )


# ---- backward compat (the old XSTS path, still present but gated) ----------

XBL_USER_AUTH = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_AUTHORIZE = "https://xsts.auth.xboxlive.com/xsts/authorize"
MS_DEVICECODE = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
MS_TOKEN = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
EPIC_ACCOUNT_BASIC = os.getenv("EPIC_ACCOUNT_BASIC",
                               os.getenv("FORTNITE_BASIC_TOKEN", "")).strip()
XSTS_RELYING_PARTY = os.getenv("EPIC_XSTS_RELYING_PARTY", "").strip()
MS_CLIENT_ID = os.getenv("MS_CLIENT_ID", "").strip()
MS_SCOPE = "XboxLive.signin offline_access"


async def _post_json(http, url, payload, headers=None):
    hdrs = {"Content-Type": "application/json", "Accept": "application/json",
            "x-xbl-contract-version": "1"}
    if headers:
        hdrs.update(headers)
    async with http.post(url, json=payload, headers=hdrs) as r:
        text = await r.text()
        if r.status not in (200, 201):
            raise XblError(f"{url} HTTP {r.status}: {text[:200]}")
        return json.loads(text)


async def xbl_user_token(http, ms_access_token):
    payload = {
        "Properties": {
            "AuthMethod": "RPS",
            "SiteName": "user.auth.xboxlive.com",
            "RpsTicket": f"d={ms_access_token}",
        },
        "RelyingParty": "http://auth.xboxlive.com",
        "TokenType": "JWT",
    }
    data = await _post_json(http, XBL_USER_AUTH, payload)
    token = data.get("Token")
    xui = (data.get("DisplayClaims") or {}).get("xui") or [{}]
    uhs = xui[0].get("uhs")
    if not token or not uhs:
        raise XblError(f"XBL user token missing fields: {data}")
    return token, uhs


async def xsts_token(http, user_token, relying_party):
    payload = {
        "Properties": {"SandboxId": "RETAIL", "UserTokens": [user_token]},
        "RelyingParty": relying_party,
        "TokenType": "JWT",
    }
    data = await _post_json(http, XSTS_AUTHORIZE, payload)
    token = data.get("Token")
    xui = (data.get("DisplayClaims") or {}).get("xui") or [{}]
    uhs = xui[0].get("uhs")
    xuid = xui[0].get("xid")
    if not token or not uhs:
        raise XblError(f"XSTS token missing fields: {data}")
    return token, uhs, xuid


async def epic_account_xbl(http, xsts, uhs, basic_token):
    form = {
        "grant_type": "external_auth",
        "external_auth_type": "xbl",
        "external_auth_token": f"XBL3.0 x={uhs};{xsts}",
        "token_type": "eg1",
    }
    headers = {
        "Authorization": f"Basic {basic_token}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": USER_AGENT,
    }
    async with http.post(f"{ACCOUNT_BASE}/account/api/oauth/token",
                         data=form, headers=headers) as r:
        body = json.loads(await r.text())
        if r.status != 200:
            raise XblError(f"Epic account xbl login HTTP {r.status}: "
                           f"{body.get('errorCode') or body}")
        return body


async def openid_id_token(http, refresh_token, basic_token):
    body = await _v2_refresh(http, refresh_token, basic_token)
    if not body.get("id_token"):
        raise XblError("v2 refresh returned no id_token")
    return body["id_token"]


async def authenticate_xbl(http, ms_access_token, *, relying_party=None, basic_token=None):
    relying_party = relying_party or XSTS_RELYING_PARTY
    basic_token = basic_token or EPIC_ACCOUNT_BASIC
    missing = []
    if not relying_party:
        missing.append("EPIC_XSTS_RELYING_PARTY (FILL #1)")
    if not basic_token:
        missing.append("EPIC_ACCOUNT_BASIC (or FORTNITE_BASIC_TOKEN)")
    if missing:
        raise XblError("missing required config: " + ", ".join(missing))
    user_token, _uhs = await xbl_user_token(http, ms_access_token)
    xsts, uhs, _xuid = await xsts_token(http, user_token, relying_party)
    session = await epic_account_xbl(http, xsts, uhs, basic_token)
    refresh = session.get("refresh_token")
    if not refresh:
        raise XblError("xbl login omitted refresh_token")
    return await openid_id_token(http, refresh, basic_token)


async def ms_device_code_login(http, client_id=None, scope=MS_SCOPE):
    client_id = client_id or MS_CLIENT_ID
    if not client_id:
        raise XblError("MS_CLIENT_ID is required for --device-code")
    async with http.post(MS_DEVICECODE,
                         data={"client_id": client_id, "scope": scope}) as r:
        dc = json.loads(await r.text())
        if "device_code" not in dc:
            raise XblError(f"devicecode failed: {dc}")
    print(f"\n[MS LOGIN] go to {dc['verification_uri']} and enter code: {dc['user_code']}\n")
    interval = int(dc.get("interval", 5))
    import time as _time
    deadline = _time.monotonic() + int(dc.get("expires_in", 900))
    while _time.monotonic() < deadline:
        await asyncio.sleep(interval)
        async with http.post(MS_TOKEN, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id,
            "device_code": dc["device_code"],
        }) as r:
            tok = json.loads(await r.text())
        if "access_token" in tok:
            return tok["access_token"], tok.get("refresh_token")
        if tok.get("error") == "authorization_pending":
            continue
        raise XblError(f"device-code token error: {tok.get('error')}")
    raise XblError("device-code login timed out")


# ---- CLI --------------------------------------------------------------------

async def _main():
    parser = argparse.ArgumentParser(description="XBL auth for eat:xbl EOS identity")
    parser.add_argument("--bootstrap", metavar="REFRESH_TOKEN",
                        help="Save a captured refresh_token and test-refresh it")
    parser.add_argument("--bootstrap-file", metavar="PATH",
                        help="Read v2_token.json from Fiddler capture and bootstrap "
                             "the refresh_token from it")
    parser.add_argument("--test", action="store_true",
                        help="Test all stored refresh_tokens (refresh + EOS exchange)")
    parser.add_argument("--list", action="store_true",
                        help="List all stored XBL accounts")
    parser.add_argument("--import-file", metavar="PATH",
                        help="Import captured_tokens.json (from capture_token.py) "
                             "and bootstrap all accounts in it")
    parser.add_argument("--ms-token", default=os.getenv("MS_ACCESS_TOKEN", ""),
                        help="(legacy XSTS path) Microsoft access token")
    parser.add_argument("--device-code", action="store_true",
                        help="(legacy XSTS path) drive Microsoft device-code login")
    args = parser.parse_args()

    if args.import_file:
        path = os.path.expanduser(args.import_file)
        if not os.path.exists(path):
            print(f"[ERROR] file not found: {path}")
            return 2
        with open(path) as f:
            captured = json.load(f)
        if not captured:
            print("[ERROR] no accounts in file")
            return 2
        print(f"[IMPORT] {len(captured)} account(s) in {path}")
        failures = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            for acct_id, entry in captured.items():
                token = entry.get("refresh_token", "")
                dn = entry.get("display_name", "")
                if not token:
                    print(f"  {acct_id[:12]}... SKIP (no refresh_token)")
                    continue
                print(f"\n  {acct_id[:12]}... {dn}")
                save_xbl_refresh(acct_id, token, display_name=dn)
                try:
                    body = await _v2_refresh(http, token, EOS_BASIC_TOKEN)
                    new_refresh = body.get("refresh_token", "")
                    new_acct = body.get("account_id", acct_id)
                    id_token = body.get("id_token", "")
                    new_dn = dn
                    if id_token:
                        idc = _decode_jwt_claims(id_token)
                        new_dn = idc.get("dn") or idc.get("eadn") or dn
                        eat = idc.get("eat", "")
                        print(f"    eat={eat!r} dn={new_dn!r}")
                    if new_refresh:
                        save_xbl_refresh(new_acct, new_refresh, display_name=new_dn)
                    print(f"    OK — chain active")
                except XblError as exc:
                    print(f"    FAIL — {exc}")
                    failures += 1
        accounts = list_xbl_accounts()
        print(f"\n[IMPORT] done — {len(accounts)} account(s) in store, {failures} failed")
        return 1 if failures else 0

    if args.bootstrap_file:
        path = os.path.expanduser(args.bootstrap_file)
        if not os.path.exists(path):
            print(f"[ERROR] file not found: {path}")
            return 2
        with open(path) as f:
            data = json.load(f)
        token = data.get("refresh_token", "")
        if not token:
            print(f"[ERROR] no refresh_token in {path}")
            return 2
        args.bootstrap = token

    if args.bootstrap:
        token = args.bootstrap.strip()
        if not (token.startswith("eg1~") or token.startswith("eyJ")):
            print("[ERROR] refresh_token should start with 'eg1~'")
            return 2
        claims = _decode_jwt_claims(token)
        account_id = claims.get("sub", "")
        eat = claims.get("eat", "")
        eam = claims.get("eam", "")
        print(f"[BOOTSTRAP] token claims: sub={account_id[:8]}..., eat={eat}, eam={eam}")
        if eat != "xbl":
            print(f"[WARN] token does not carry eat:xbl (got {eat!r}) — the refresh "
                  "chain may not produce eat:xbl id_tokens")
        dn = claims.get("dn") or claims.get("eadn") or ""
        save_xbl_refresh(account_id, token, display_name=dn)
        print(f"[BOOTSTRAP] saved to {XBL_REFRESH_FILE} (account={account_id[:8]}, dn={dn!r})")

        print("[BOOTSTRAP] testing refresh...")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            try:
                body = await _v2_refresh(http, token, EOS_BASIC_TOKEN)
                id_token = body.get("id_token", "")
                new_refresh = body.get("refresh_token", "")
                acct = body.get("account_id", "")
                if new_refresh:
                    new_dn = dn
                    if id_token:
                        idc = _decode_jwt_claims(id_token)
                        new_dn = idc.get("dn") or idc.get("eadn") or dn
                    save_xbl_refresh(acct or account_id, new_refresh, display_name=new_dn)
                    print(f"[BOOTSTRAP] new refresh_token saved (chain active)")
                if id_token:
                    id_claims = _decode_jwt_claims(id_token)
                    print(f"[BOOTSTRAP] id_token eat={id_claims.get('eat')!r}  "
                          f"dn={id_claims.get('dn')!r}  account={acct}")
                    if id_claims.get("eat") == "xbl":
                        print("[OK] eat:xbl confirmed — ready for lobby_bot.py")
                    else:
                        print("[WARN] eat:xbl NOT in id_token — check the token source")
                else:
                    print("[WARN] no id_token in response")
                ft = body.get("access_token", "")
                if ft:
                    print(f"[BOOTSTRAP] fortnite bearer: {ft[:20]}... ({len(ft)} chars)")
            except XblError as exc:
                print(f"[FAIL] refresh test: {exc}")
                print("       the saved token is kept — fix the issue and --test again")
                return 1
        return 0

    if args.list:
        accounts = list_xbl_accounts()
        if not accounts:
            print(f"[INFO] no accounts in {XBL_REFRESH_FILE}")
            return 0
        for a in accounts:
            stored = load_xbl_refresh(a["accountId"])
            print(f"  {a['accountId'][:8]}... {a['accountName']:<20s} updated={stored.get('updated_at','?')}")
        print(f"\n{len(accounts)} XBL account(s) stored")
        return 0

    if args.test:
        accounts = list_xbl_accounts()
        if not accounts:
            print(f"[ERROR] no {XBL_REFRESH_FILE} — run --bootstrap first")
            return 2
        failures = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            for a in accounts:
                aid = a["accountId"]
                name = a["accountName"]
                print(f"\n[TEST] {name} ({aid[:8]}...)")
                try:
                    eos = await xbl_refresh_to_eos(http, account_id=aid)
                    acct = eat_claim(eos.access_token)
                    has_xbl = "xbl" in str(acct)
                    ft = eos.fortnite_access_token
                    print(f"  puuid={eos.product_user_id[:12]}... eat:xbl={'YES' if has_xbl else 'NO'} bearer={len(ft)}ch")
                except (XblError, RuntimeError) as exc:
                    print(f"  [FAIL] {exc}")
                    failures += 1
        print(f"\n{len(accounts)} tested, {failures} failed")
        return 1 if failures else 0

    # Legacy XSTS path
    if not XSTS_RELYING_PARTY:
        print("Legacy XSTS path not configured.  Use --bootstrap or --test instead.")
        print(f"  --bootstrap <refresh_token>  save a Fiddler-captured token")
        print(f"  --test                       test the stored refresh chain")
        return 2

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
        if args.device_code:
            ms_token, refresh = await ms_device_code_login(http)
            print(f"[MS] access token acquired; refresh_token={'yes' if refresh else 'no'}")
        else:
            ms_token = args.ms_token
            if not ms_token:
                print("provide --ms-token or --device-code (or use --bootstrap / --test)")
                return 2
        try:
            id_token = await authenticate_xbl(http, ms_token)
        except XblError as exc:
            print(f"[FAIL] {exc}")
            return 1
        acct = eat_claim(id_token)
        print(f"[OK] Epic id_token minted  account claim: {json.dumps(acct)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
