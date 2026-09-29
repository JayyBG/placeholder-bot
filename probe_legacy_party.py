#!/usr/bin/env python3
"""Probe: legacy (MCP ticket + WebSocket) party matchmaking.

Requests one signed ticket per account with the SAME partyId and
partyPlayerIds=[all four], then opens each account's matchmaking WebSocket.
This is the shape the real client uses for a party. Reports match/Play/errors.

Never prints tokens.
"""
import asyncio
import os
import secrets
import sys

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

import aiohttp  # noqa: E402

import lobby_bot  # noqa: E402
from lobby_bot import LobbyBot  # noqa: E402


async def main():
    playlist = sys.argv[1] if len(sys.argv) > 1 else "playlist_sunflowersquad"
    region = os.getenv("DEFAULT_REGION", "EU").strip().upper() or "EU"
    wait = int(sys.argv[2]) if len(sys.argv) > 2 else 150

    lobby_bot.MM_TRANSPORT = "legacy"
    lobby_bot.MM_CHURN = False

    accounts = lobby_bot.load_accounts()[:4]
    if len(accounts) < 4:
        print(f"need 4 accounts, have {len(accounts)}")
        return 1

    party_id = (f"{secrets.token_hex(16)}-{lobby_bot.FORTNITE_BUILD_ID}-default")
    run = lobby_bot.MMRun("legacy-party", 4, playlist, region, "",
                          party_accounts=accounts, party_id=party_id)
    run.party = type("P", (), {"intact": staticmethod(lambda: True)})()

    import ssl

    bot = object.__new__(LobbyBot)
    timeout = aiohttp.ClientTimeout(total=200, connect=10, sock_read=None)
    bot.mm_ssl_context = ssl.create_default_context()
    if lobby_bot.FIDDLER_PROXY and lobby_bot.FIDDLER_CA_CERT:
        cert_path = os.path.join(lobby_bot.BASE_DIR, lobby_bot.FIDDLER_CA_CERT)
        bot.mm_ssl_context.load_verify_locations(cafile=cert_path)
    bot.http = aiohttp.ClientSession(timeout=timeout,
                                     connector=aiohttp.TCPConnector(
                                         ssl=bot.mm_ssl_context))

    async def _noop(*_args, **_kwargs):
        return None
    bot.update_status = _noop

    print(f"playlist={playlist} region={region} party={party_id[:12]}")

    async def stopper():
        await asyncio.sleep(wait)
        run.stop_event.set()
    stopper_task = asyncio.create_task(stopper())

    try:
        await asyncio.gather(*[
            bot.run_account(None, run, account) for account in accounts])
    finally:
        stopper_task.cancel()
        await asyncio.gather(stopper_task, return_exceptions=True)
        await bot.http.close()

    print(f"connected={len(run.connected)} queued={len(run.queued)} "
          f"matched={len(run.matched)} played={len(run.played)} "
          f"match_id={run.match_id}")
    for account_id, error in run.errors.items():
        print(f"  error {account_id[:8]}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
