# Placeholder Bot

A Discord bot that authenticates multiple Fortnite accounts and drives Epic's
matchmaking services. It supports independent-account queueing (`/mm`) and
four-account party queueing (`/mmparty`, `/mmparties`, `/runall`), with live
status dashboards, rank display, and match history.

> This repository intentionally contains **no credentials**. Configuration and
> account data live in local, git-ignored files that each user creates from the
> provided `*.example` templates.

## Requirements

- Python **3.11** (the party dependency's `lxml` build fails on 3.14 on some machines).
- A Discord application/bot and its token.
- One or more Fortnite accounts with device-auth credentials (`accounts.json`).

## Setup

```sh
git clone <repo-url>
cd placeholder_bot_package

python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env                 # then fill in real values
cp accounts.example.json accounts.json   # then add your accounts
```

Edit `.env`:

- `DISCORD_TOKEN` — your Discord **bot** token.
- `DISCORD_OWNER_IDS` — your Discord user ID (comma-separated for several).
- `FORTNITE_BASIC_TOKEN` / `EOS_BASIC_TOKEN` / `SWITCH_BASIC_TOKEN` — Epic OAuth
  client credentials used by the matchmaking and device-auth scripts.

Edit `accounts.json` (one entry per account):

```json
{
  "accounts": [
    {
      "accountName": "ExampleAccount",
      "accountId": "…",
      "deviceId": "…",
      "secret": "…"
    }
  ]
}
```

Optional local state files (also git-ignored), copied from their examples if used:

- `device_auths.json` — device auths keyed by account name (legacy generator output).
- `refresh_tokens.json` — refresh tokens keyed by account ID.
- `parties.json` — saved four-account lineups for `/runall`.

### Getting device auths

- `device_auth_generator_ios.py` — iOS-scoped, looping generator; appends to
  `accounts.json` and saves refresh tokens to `refresh_tokens.json`.
- `mint_device_auth.py` / `mint_and_test.py` — mint and verify a single auth.

Run them with the project venv, e.g. `.venv/bin/python device_auth_generator_ios.py`.

## Running the bot

```sh
.venv/bin/python bot.py
```

Launching with `python3 bot.py` also auto-switches to `.venv` when present.
Slash commands sync on connect. After editing files, stop and restart the bot.

## Discord commands

| Command | Purpose |
| --- | --- |
| `/mm` | Start independent-account matchmaking (churn: queue, match, requeue). |
| `/mmparty` | Pick one leader + three members and queue them as a four-player party. |
| `/mmparties` | Queue several four-account parties in one command. |
| `/runall` | Queue every party saved in `parties.json`. |
| `/mmclone` | Clone an active run to a new region/subregion. |
| `/mmstop` | Stop a specific run (by `run_id`). |
| `/mmstatus` | Dashboard of all active runs. |
| `/mmhistory` | Recent match history. |
| `/mmaccounts` | List loaded accounts. |
| `/mmmultiticket` | Fire N tickets from one account (duplicate-queue test). |

Party assembly, ticket transport, and live findings are documented in
[`PARTY_README.md`](PARTY_README.md).

## Configuration

All runtime configuration is read from `.env` (see `.env.example`). Notable keys:

- `DEFAULT_PLAYLIST`, `DEFAULT_REGION`, `MM_REQUEUE_DELAY`, `MM_CHURN`
- `MM_TRANSPORT`, `MM_PARTY_TRANSPORT`, `MM_PARTY_LAYER`
- `MM_PLATFORM_GROUP`, `MM_PLATFORM`, `MM_INPUT_TYPE`, `MM_MICROPHONE`,
  `MM_SQUAD_FILL`, `MM_BUILD_MODE`, `MM_RANKED`, `MM_TEAM_SIZE`
- `FIDDLER_PROXY`, `FIDDLER_CA_CERT` (optional traffic capture)

`main_profile.json` / `unranked_profile.json` mirror the main client's
matchmaking attributes and override the `MM_*` defaults.

## Tests

Offline unit tests (no live servers required):

```sh
.venv/bin/python -m unittest discover -s tests -v
```

## Files that must never be committed

`.gitignore` already excludes these. Keep them local:

- `.env` (and any `.env.*` except `.env.example`)
- `accounts.json`, `device_auths.json`, `refresh_tokens.json`, `parties.json`
- `.refresh_token.txt`, backups (`*.bak*`), caches, `.venv/`

## Security

The real Discord, Epic, and account credentials are **not** in this repo. If a
credential is ever exposed (shared, committed, or pasted), rotate/revoke it:
regenerate the Discord bot token, the Epic OAuth client tokens, and the affected
account device-auth/refresh-token pairs.
