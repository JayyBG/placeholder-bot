# -*- coding: utf-8 -*-
"""
DeviceAuthGenerator — iOS-scoped, auto-looping.
Appends device auths to accounts.json (deduped by accountId).
Saves refresh tokens to refresh_tokens.json.
Ctrl+C to stop.

Writes directly to accounts.json in the bot's native format.
Original: Oli 2019-2024, Commons Clause / Apache 2.0 Modified.
"""

import asyncio
import json
import os
import platform
import webbrowser

import aiohttp
from dotenv import load_dotenv


__version__ = "1.3.2-ios-loop"

load_dotenv()

SWITCH_TOKEN = os.getenv("SWITCH_BASIC_TOKEN", "").strip()
IOS_TOKEN = (os.getenv("FORTNITE_BASIC_TOKEN") or os.getenv("EOS_BASIC_TOKEN", "")).strip()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
REFRESH_FILE = os.path.join(BASE_DIR, "refresh_tokens.json")


class EpicUser:
    def __init__(self, data: dict = {}):
        self.raw = data
        self.access_token = data.get("access_token", "")
        self.refresh_token = data.get("refresh_token", "")
        self.account_id = data.get("account_id", "")
        self.client_id = data.get("client_id", "")
        self.display_name = data.get("displayName", "")


class EpicGenerator:
    def __init__(self) -> None:
        self.http: aiohttp.ClientSession = None
        self.access_token = ""
        self.user_agent = f"DeviceAuthGenerator/{__version__} {platform.system()}/{platform.version()}"

    async def start(self) -> None:
        self.http = aiohttp.ClientSession(headers={"User-Agent": self.user_agent})
        self.access_token = await self.get_access_token()

        print(f"DeviceAuthGenerator v{__version__} (iOS-scoped, auto-loop)")
        print(f"accounts.json: {self._existing_count()} entries currently")
        print("Ctrl+C to stop.\n")

        minted = 0
        while True:
            print(f"\n--- mint #{minted + 1} ---")

            try:
                device_code = await self.create_device_code()
            except Exception as exc:
                print(f"failed to create device code: {exc}")
                await asyncio.sleep(5)
                continue

            webbrowser.open(device_code[0], new=1)
            print(f"opened: {device_code[0]}")
            print("log into the NEXT account in that browser tab. waiting...")

            try:
                user = await self.wait_for_device_code_completion(code=device_code[1])
            except KeyboardInterrupt:
                print("\ninterrupted.")
                break
            except Exception as exc:
                print(f"wait_for_device_code failed: {exc}")
                await asyncio.sleep(3)
                continue

            if not user or not user.account_id:
                print("login did not complete — retrying.")
                continue

            try:
                device_auth = await self.create_device_auth(user)
            except Exception as exc:
                print(f"deviceAuth failed: {exc}")
                continue

            self._merge_into_accounts(device_auth, user)
            self._save_refresh_token(user)

            minted += 1
            name = user.display_name or device_auth["accountId"][:8]
            print(f"✓ added: {name} ({device_auth['accountId'][:8]}...)")
            print(f"  accounts.json now has {self._existing_count()} entries")

        await self.http.close()
        print(f"\ndone — minted {minted} account(s) this session.")

    async def get_access_token(self) -> str:
        async with self.http.request(
            method="POST",
            url="https://account-public-service-prod.ol.epicgames.com/account/api/oauth/token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"basic {SWITCH_TOKEN}",
            },
            data={"grant_type": "client_credentials"},
        ) as request:
            data = await request.json()
        return data["access_token"]

    async def create_device_code(self) -> tuple:
        async with self.http.request(
            method="POST",
            url="https://account-public-service-prod03.ol.epicgames.com/account/api/oauth/deviceAuthorization",
            headers={
                "Authorization": f"bearer {self.access_token}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        ) as request:
            data = await request.json()
        return data["verification_uri_complete"], data["device_code"]

    async def wait_for_device_code_completion(self, code: str) -> EpicUser:
        while True:
            async with self.http.request(
                method="POST",
                url="https://account-public-service-prod03.ol.epicgames.com/account/api/oauth/token",
                headers={
                    "Authorization": f"basic {SWITCH_TOKEN}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": "device_code", "device_code": code},
            ) as request:
                token = await request.json()
                if request.status == 200:
                    break
                err = token.get("errorCode", "")
                if err in (
                    "errors.com.epicgames.account.oauth.authorization_pending",
                    "errors.com.epicgames.not_found",
                ):
                    pass
                else:
                    print(json.dumps(token, indent=4))
            await asyncio.sleep(5)

        async with self.http.request(
            method="GET",
            url="https://account-public-service-prod03.ol.epicgames.com/account/api/oauth/exchange",
            headers={"Authorization": f"bearer {token['access_token']}"},
        ) as request:
            exchange = await request.json()

        async with self.http.request(
            method="POST",
            url="https://account-public-service-prod03.ol.epicgames.com/account/api/oauth/token",
            headers={
                "Authorization": f"basic {IOS_TOKEN}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "exchange_code",
                "exchange_code": exchange["code"],
            },
        ) as request:
            auth_information = await request.json()
            return EpicUser(data=auth_information)

    async def create_device_auth(self, user: EpicUser) -> dict:
        async with self.http.request(
            method="POST",
            url="https://account-public-service-prod.ol.epicgames.com/"
                f"account/api/public/account/{user.account_id}/deviceAuth",
            headers={
                "Authorization": f"bearer {user.access_token}",
                "Content-Type": "application/json",
            },
        ) as request:
            data = await request.json()
        return {
            "accountId": data["accountId"],
            "deviceId": data["deviceId"],
            "secret": data["secret"],
        }

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------

    def _load_accounts(self) -> dict:
        if not os.path.isfile(ACCOUNTS_FILE):
            return {"accounts": []}
        try:
            with open(ACCOUNTS_FILE, "r", encoding="utf-8") as fp:
                data = json.load(fp)
        except Exception:
            return {"accounts": []}
        if isinstance(data, list):
            data = {"accounts": data}
        if not isinstance(data, dict) or "accounts" not in data:
            data = {"accounts": []}
        return data

    def _existing_count(self) -> int:
        return len(self._load_accounts().get("accounts", []))

    def _merge_into_accounts(self, device_auth: dict, user: EpicUser) -> None:
        data = self._load_accounts()
        by_id = {
            a["accountId"]: a
            for a in data["accounts"]
            if isinstance(a, dict) and a.get("accountId")
        }
        by_id[device_auth["accountId"]] = {
            "accountName": user.display_name or device_auth["accountId"][:8],
            "accountId": device_auth["accountId"],
            "deviceId": device_auth["deviceId"],
            "secret": device_auth["secret"],
        }
        data["accounts"] = list(by_id.values())
        with open(ACCOUNTS_FILE, "w", encoding="utf-8") as fp:
            json.dump(data, fp, indent=4)

    def _save_refresh_token(self, user: EpicUser) -> None:
        if os.path.isfile(REFRESH_FILE):
            try:
                with open(REFRESH_FILE, "r", encoding="utf-8") as fp:
                    store = json.load(fp)
            except Exception:
                store = {}
        else:
            store = {}
        store[user.account_id] = {
            "accountName": user.display_name,
            "refreshToken": user.refresh_token,
        }
        with open(REFRESH_FILE, "w", encoding="utf-8") as fp:
            json.dump(store, fp, indent=4)


if __name__ == "__main__":
    gen = EpicGenerator()
    try:
        asyncio.run(gen.start())
    except KeyboardInterrupt:
        print("\nstopped.")