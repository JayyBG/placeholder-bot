import asyncio
import sys
from urllib.parse import urlencode

import aiohttp


MM_BASE = "https://fortnite-public-service-prod11.ol.epicgames.com"
ACCOUNT_ID = "a57f0d6bd9654dbaad88424f83e88f5b"
BUILD_ID = "57379872"
PLAYLIST = "playlist_creative_playonly"
REGION = "EU"
SUBREGIONS = "GB,FR,DE,IL,VA,OH,IA,BAH,TX,MX,NCAL,OR,SAO,TOK,MUM,SYD"
USER_AGENT = "Fortnite/++Fortnite+Release-42.20-CL-57985559 IOS/26.6"


def build_url():
    query = {
        "partyPlayerIds": ACCOUNT_ID,
        "bucketId": f"{BUILD_ID}:1:{REGION}:{PLAYLIST}",
        "player.platform": "iOS",
        "player.subregions": SUBREGIONS,
        "player.option.playlist": PLAYLIST,
        "player.option.regionId": REGION,
        "player.option.buildId": BUILD_ID,
        "player.option.hotfixId": "1",
        "player.option.groupId": "All",
        "player.option.linkCode": PLAYLIST,
        "party.WIN": "true",
        "input.KBM": "false",
        "player.input": "Touch",
        "player.option.microphoneEnabled": "true",
        "player.option.uiLanguage": "en",
        "player.option.crossplayOptOut": "false",
        "player.option.preserveSquad": "false",
        "player.option.privateMMS": "true",
        "player.option.fillTeam": "false",
        "player.option.partyId": "test",
        "player.option.splitScreen": "false",
    }
    return (
        f"{MM_BASE}/fortnite/api/game/v2/matchmakingservice/ticket/player/"
        f"{ACCOUNT_ID}?{urlencode(query)}"
    )


async def try_header(label, auth_value):
    url = build_url()
    headers = {
        "Authorization": auth_value,
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
    }
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=headers) as r:
            text = await r.text()
            print(f"\n=== {label} ===")
            print(f"HTTP {r.status}")
            print(text[:500])


async def main():
    if len(sys.argv) < 2:
        print("usage: python3 test_ticket.py <EOS_JWT> [<EPIC_BEARER>]")
        return

    jwt = sys.argv[1]
    epic = sys.argv[2] if len(sys.argv) > 2 else None

    await try_header("EOS JWT — 'Bearer' scheme", f"Bearer {jwt}")
    await try_header("EOS JWT — 'bearer' scheme", f"bearer {jwt}")
    await try_header("EOS JWT — bare, no scheme", jwt)

    if epic:
        await try_header("EPIC bearer — 'Bearer' scheme (control)", f"Bearer {epic}")


if __name__ == "__main__":
    asyncio.run(main())