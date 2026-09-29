import asyncio
import base64
import json
import sys

import aiohttp


EOS_CLIENT_ID = "af43dc71dd91452396fcdffbd7a8e8a9"
EOS_CLIENT_SECRET = "4YXvSEBLFRPLh1hzGZAkfOi5mqupFohZ"
ACCOUNT_OAUTH_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/oauth/token"
DEVICE_AUTH_URL = "https://account-public-service-prod.ol.epicgames.com/account/api/public/account/{account_id}/deviceAuth"
FORTNITE_USER_AGENT = "Fortnite/++Fortnite+Release-42.20-CL-57985559 IOS/26.6"


def _basic(cid, csec):
    return base64.b64encode(f"{cid}:{csec}".encode()).decode()


async def password_grant(session, email, password, two_factor_code=None):
    form = {"grant_type": "password", "username": email, "password": password}
    if two_factor_code:
        form["two_factor_code"] = two_factor_code
    headers = {
        "Authorization": f"Basic {_basic(EOS_CLIENT_ID, EOS_CLIENT_SECRET)}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": FORTNITE_USER_AGENT,
    }
    async with session.post(ACCOUNT_OAUTH_URL, data=form, headers=headers) as r:
        body = await r.json(content_type=None)
        return r.status, body


async def create_device_auth(session, access_token, account_id):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": FORTNITE_USER_AGENT,
    }
    async with session.post(DEVICE_AUTH_URL.format(account_id=account_id), json={}, headers=headers) as r:
        body = await r.json(content_type=None)
        return r.status, body


async def grant_device_auth(session, account_id, device_id, secret):
    form = {
        "grant_type": "device_auth",
        "account_id": account_id,
        "device_id": device_id,
        "secret": secret,
    }
    headers = {
        "Authorization": f"Basic {_basic(EOS_CLIENT_ID, EOS_CLIENT_SECRET)}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": FORTNITE_USER_AGENT,
    }
    async with session.post(ACCOUNT_OAUTH_URL, data=form, headers=headers) as r:
        body = await r.json(content_type=None)
        return r.status, body


async def main(email, password):
    timeout = aiohttp.ClientTimeout(total=60, connect=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        print("[1] password grant")
        status, body = await password_grant(session, email, password)
        print(f"    HTTP {status}")
        print("   ", json.dumps(body)[:400])

        if status != 200 and isinstance(body, dict):
            code = body.get("errorCode", "")
            if "two_factor" in code:
                code_input = input("    2FA code: ").strip()
                status, body = await password_grant(session, email, password, code_input)
                print(f"    HTTP {status}")
                print("   ", json.dumps(body)[:400])

        if status != 200 or not body.get("access_token"):
            print("password grant failed — cannot continue")
            return

        access_token = body["access_token"]
        account_id = body["account_id"]
        print(f"    account_id={account_id}")

        print("[2] POST /deviceAuth (mint)")
        status, dev = await create_device_auth(session, access_token, account_id)
        print(f"    HTTP {status}")
        print("   ", json.dumps(dev))

        if status != 200 or not dev.get("secret"):
            print("deviceAuth mint failed — cannot continue")
            return

        device_id = dev["deviceId"]
        secret = dev["secret"]
        print(f"    deviceId={device_id}")
        print(f"    secret={secret}")

        print("[3] grant device_auth with minted triple — IMMEDIATELY, no save, no verify step")
        status, grant = await grant_device_auth(session, account_id, device_id, secret)
        print(f"    HTTP {status}")
        print("   ", json.dumps(grant))

        if status == 200 and grant.get("access_token"):
            print("\nRESULT: the triple works when minted and granted in the same run.")
            print("Anything that touches the tuple between mint and grant is what kills it.")
        elif status != 200 and grant.get("numericErrorCode") == 18031:
            print("\nRESULT: 18031 immediately after a fresh mint.")
            print("The mint call itself is not producing a live triple for this account+client.")
        else:
            print("\nRESULT: see response above.")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(f"usage: python3 {sys.argv[0]} <email> <password>")
        sys.exit(1)
    asyncio.run(main(sys.argv[1], sys.argv[2]))