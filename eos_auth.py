"""EOS identity exchange captured from the client's external_auth request."""

import secrets
from dataclasses import dataclass, field


EOS_AUTH_URL = "https://api.epicgames.dev/auth/v1/oauth/token"


async def authenticate_account(session, *, account, basic_token, deployment_id, proxy=None):
    """Try the captured EG1 -> OpenID refresh -> EOS exchange per account.

    Returns an EOSIdentity that also carries the Fortnite access_token from
    the device_auth response. That token is required by the Fortnite game
    service for the post-match session join (/matchmaking/session/...).
    """
    headers = {"Authorization": f"Basic {basic_token}"}

    async def grant(url, form, stage):
        async with session.post(url, data=form, headers=headers, proxy=proxy) as response:
            if response.status != 200:
                raise RuntimeError(f"{stage} HTTP {response.status}")
            result = await response.json(content_type=None)
            if not isinstance(result, dict):
                raise RuntimeError(f"{stage} returned invalid JSON data")
            return result

    device = await grant(
        "https://account-public-service-prod.ol.epicgames.com/account/api/oauth/token",
        {"grant_type": "device_auth", "account_id": account["accountId"],
         "device_id": account["deviceId"], "secret": account["secret"],
         "token_type": "eg1"}, "Epic device login")
    fortnite_access_token = device.get("access_token") or ""
    refresh = device.get("refresh_token")
    if not refresh:
        raise RuntimeError("Epic device login omitted refresh_token")
    identity = await grant("https://api.epicgames.dev/epic/oauth/v2/token", {
        "grant_type": "refresh_token", "refresh_token": refresh,
        "scope": "basic_profile friends_list presence openid",
        "deployment_id": deployment_id,
    }, "Epic ID-token exchange")
    if identity.get("account_id") != account["accountId"]:
        raise RuntimeError("Epic ID-token exchange account mismatch")
    if not identity.get("id_token"):
        raise RuntimeError("Epic ID-token exchange omitted id_token")
    eos_identity = await exchange_epic_id_token(
        session, epic_id_token=identity["id_token"], basic_token=basic_token,
        deployment_id=deployment_id, proxy=proxy)
    return EOSIdentity(
        access_token=eos_identity.access_token,
        product_user_id=eos_identity.product_user_id,
        expires_in=eos_identity.expires_in,
        fortnite_access_token=fortnite_access_token,
        epic_id_token=identity["id_token"],
    )


@dataclass(frozen=True)
class EOSIdentity:
    access_token: str = field(repr=False)
    product_user_id: str
    expires_in: int
    fortnite_access_token: str = field(repr=False, default="")
    # OpenID JWT from the epic/oauth/v2 refresh. Kept for the game-service
    # session handshake, which rejects non-JWT bearers.
    epic_id_token: str = field(repr=False, default="")


async def exchange_epic_id_token(session, *, epic_id_token, basic_token,
                                 deployment_id, proxy=None):
    """Exchange an Epic ID token, not an Epic access token, for EOS identity."""
    if not epic_id_token or not basic_token or not deployment_id:
        raise ValueError("EOS exchange requires an Epic ID token, Basic credentials and deployment ID")
    form = {
        "grant_type": "external_auth",
        "external_auth_type": "epicgames_id_token",
        "external_auth_token": epic_id_token,
        "deployment_id": deployment_id,
        "nonce": secrets.token_urlsafe(16),
    }
    headers = {"Authorization": f"Basic {basic_token}"}
    async with session.post(EOS_AUTH_URL, data=form, headers=headers,
                            proxy=proxy) as response:
        if response.status != 200:
            raise RuntimeError(f"EOS authentication HTTP {response.status}")
        body = await response.json(content_type=None)
    if not isinstance(body, dict):
        raise RuntimeError("EOS authentication returned invalid JSON data")
    token = body.get("access_token")
    player_id = body.get("product_user_id")
    if not isinstance(token, str) or not token or not isinstance(player_id, str) or not player_id:
        raise RuntimeError("EOS authentication omitted access_token or product_user_id")
    if body.get("deployment_id") != deployment_id:
        raise RuntimeError("EOS authentication returned a different deployment")
    try:
        expires_in = int(body["expires_in"])
    except (KeyError, ValueError, TypeError):
        raise RuntimeError("EOS authentication omitted a valid expiry") from None
    if expires_in <= 0:
        raise RuntimeError("EOS authentication returned an expired token")
    return EOSIdentity(token, player_id, expires_in)