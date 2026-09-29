import asyncio
import base64
import json
import os
import sys
import uuid
from typing import Optional

import aiohttp


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDS_FILE = os.path.join(BASE_DIR, "credentials.txt")
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
REFRESH_FILE = os.path.join(BASE_DIR, "refresh_tokens.json")

EOS_CLIENT_ID = "af43dc71dd91452396fcdffbd7a8e8a9"
EOS_CLIENT_SECRET = "4YXvSEBLFRPLh1hzGZAkfOi5mqupFohZ"
ACCOUNT_OAUTH_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/oauth/token"
ACCOUNT_DEVICE_AUTH_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/public/account/{account_id}/deviceAuth"
FORTNITE_USER_AGENT = "Fortnite/++Fortnite+Release-42.20-CL-57985559 IOS/26.6"


def basic(cid, csecret):
    return base64.b64encode(f"{cid}:{csecret}".encode()).decode()


async def password_grant(session, email, password, two_factor_code=None):
    form = {
        "grant_type": "password",
        "username": email,
        "password": password,
    }
    if two_factor_code:
        form["two_factor_code"] = two_factor_code
    headers = {
        "Authorization": f"Basic {basic(EOS_CLIENT_ID, EOS_CLIENT_SECRET)}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": FORTNITE_USER_AGENT,
    }
    async with session.post(ACCOUNT_OAUTH_URL, data=form, headers=headers) as r:
        body = await r.json(content_type=None)
        return r.status, body


async def create_device_auth(session, access_token, account_id):
    url = ACCOUNT_DEVICE_AUTH_URL.format(account_id=account_id)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": FORTNITE_USER_AGENT,
    }
    async with session.post(url, json={}, headers=headers) as r:
        body = await r.json(content_type=None)
        return r.status, body


async def mint_one(session, email, password, accounts_out):
    print(f"\n=== {email} ===")
    status, body = await password_grant(session, email, password)
    # Handle 2FA
    if status != 200 and isinstance(body, dict):
        code = body.get("errorCode", "")
        if "two_factor_authentication_required" in code or body.get("error") == "two_factor_authentication_required":
            print("2FA required. Check the account's email for a code.")
            code_input = await asyncio.to_thread(input, "Enter 2FA code: ")
            status, body = await password_grant(session, email, password, code_input.strip())
        elif body.get("errorCode") == "errors.com.epicgames.account.invalid_account_credentials":
            # maybe needs challenge flow
            pass
    if status != 200 or not isinstance(body, dict) or "access_token" not in body:
        err = body.get("errorCode") if isinstance(body, dict) else f"HTTP {status}"
        msg = body.get("errorMessage") if isinstance(body, dict) else ""
        print(f"  FAILED: {err} — {msg}")
        return None, None

    access_token = body["access_token"]
    refresh_token = body.get("refresh_token")
    account_id = body.get("account_id")
    display_name = body.get("displayName") or ""
    print(f"  login ok: {account_id[:8]} ({display_name})")

    status, dev = await create_device_auth(session, access_token, account_id)
    if status != 200 or not isinstance(dev, dict) or not dev.get("secret"):
        err = dev.get("errorCode") if isinstance(dev, dict) else f"HTTP {status}"
        msg = dev.get("errorMessage") if isinstance(dev, dict) else ""
        print(f"  deviceAuth FAILED: {err} — {msg}")
        return None, (account_id, refresh_token)

    entry = {
        "accountName": display_name or account_id[:8],
        "accountId": dev.get("accountId", account_id),
        "deviceId": dev["deviceId"],
        "secret": dev["secret"],
    }
    print(f"  MINTED: {entry['accountId'][:8]} | {entry['deviceId'][:8]} | secret ok")
    return entry, (account_id, refresh_token)


async def main():
    if not os.path.exists(CREDS_FILE):
        print(f"Missing {CREDS_FILE}. Put 'email:password' lines there.")
        return
    with open(CREDS_FILE, "r") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]

    creds = []
    for ln in lines:
        if ":" not in ln:
            continue
        email, password = ln.split(":", 1)
        creds.append((email.strip(), password.strip()))

    print(f"Loaded {len(creds)} credentials from {CREDS_FILE}")

    timeout = aiohttp.ClientTimeout(total=60, connect=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        new_accounts = []
        refresh_tokens = {}
        for email, password in creds:
            try:
                entry, rt = await mint_one(session, email, password, new_accounts)
            except Exception as exc:
                print(f"  exception: {type(exc).__name__}: {exc}")
                entry, rt = None, None
            if entry:
                new_accounts.append(entry)
            if rt:
                account_id, refresh_token = rt
                if refresh_token:
                    refresh_tokens[account_id] = {
                        "email": email,
                        "refreshToken": refresh_token,
                    }

    # write
    with open(ACCOUNTS_FILE, "w") as f:
        json.dump({"accounts": new_accounts}, f, indent=2)
    with open(REFRESH_FILE, "w") as f:
        json.dump(refresh_tokens, f, indent=2)
    print(f"\nWrote {len(new_accounts)} accounts to {ACCOUNTS_FILE}")
    print(f"Wrote {len(refresh_tokens)} refresh tokens to {REFRESH_FILE}")


if __name__ == "__main__":
    asyncio.run(main())