# Choose a party in Discord

## Party rank display

The public party status includes each account's rank and the highest party
rank for the selected playlist. It reads the playlist's rating type from Epic's
Links metadata, selects the active Habanero rank track, and reads each member's
current rank. It refreshes every five minutes while the run is active.

Missing, ambiguous, unavailable, or unsupported rank data displays **Unknown**.
If any member's rank is unknown, the party rank is also unknown. Explicit
never-ranked progress displays **Unranked**; missing data does not. The display
is a read-only account-rank snapshot, not confirmation of the opponents' ranks
or the matchmaker's internal bracket. Lookup failures do not stop matchmaking.

Rank lookup API reference:
https://rebootpy.readthedocs.io/en/stable/_modules/rebootpy/http.html

## Starting the bot

Start the bot with the project's Python 3.11 environment:

```sh
.venv/bin/python bot.py
```

The bot syncs its slash commands when it connects.
Launching `python3 bot.py` also switches to this project's `.venv` automatically
when it exists. After updating the files, stop the old bot process and start it
again; an already running process keeps using its original Python environment.

Use `/mmparty` and select:

- `leader`: your Platinum+ account.
- `member1`, `member2`, `member3`: the three accounts you want with it.
- `playlistid`: the four-player Squads playlist you want to queue.
- `region` and `subregion`: optional matchmaking locations.

Account fields autocomplete from `accounts.json`. You can also enter an exact
account name or account ID. Duplicate names require selecting the account ID.
All four accounts must already be configured with device credentials.
The bot does not verify their ranks or change Fortnite's rank rules.

`/mmstatus` shows the selected lineup and party state. `/mmstop run_id:...`
stops the queue and disconnects the four party clients. To choose a different
lineup, stop the previous run and use `/mmparty` again. Different parties need
different accounts; all four accounts are reserved together.

The command logs in the four accounts using persistent party connections,
joins the three members to the leader, verifies membership, and then queues the
party. During assembly the leader's party is public with join confirmation
restricted to the selected accounts; it is made private before queueing. A lost
member or changed leader stops the group queue. The existing churn/hold setting
applies to the group. `/mm` remains the command for independent accounts.
`/mmclone` cannot clone parties; use `/mmparty`.

### Party ticket sequence

Parties use the **legacy MCP/WebSocket transport** by default
(`MM_PARTY_TRANSPORT=legacy`). Each member requests its own signed ticket with
the same `player.option.partyId` and `partyPlayerIds` = the full roster, then
opens its own matchmaking WebSocket. This is the shape the real client uses
for a party and the only one that has produced a live match
(`matched=4`, one shared `matchId`, verified 2026-09-25).

The EOS v2 ticket body cannot express a party: a ticket listing all members
is accepted but never matched. `MM_PARTY_TRANSPORT=eos` keeps the old
per-member EOS path for experiments (`MM_PARTY_TICKET_MODE=all|leader`). It
does not match a party.

`/mm` (independent accounts) still honours `MM_TRANSPORT`.

With persistent pooling enabled, a lost-ticket heartbeat 404 triggers up to
three delayed replacement attempts while the party remains intact. Other
errors are not retried.

### Live findings (2026-09-25, probe_party_ticket.py / probe_legacy_party.py)

- **Solo EOS tickets match.** 4 independent EOS tickets on
  `playlist_sunflowersquad`, EU, with `main_profile.json` matched immediately
  (`matched=4`). The playlist, `Ranked=Ranked`, build id and attributes are
  valid.
- **EOS ticket lifetime is a fixed 120s and the heartbeat does not extend
  it.** Tickets heartbeated every 2s for 160s were deleted at exactly 120s;
  the next heartbeat returned `ticket_heartbeat_failure.200007`
  (`Ticket <id> does not exist`, `matchmaking-connection-service`).
- **EOS `partyMembers` must include the owner** (excluding self → HTTP 409
  `ticket_creation_failure.200003`), and **a full roster never matches**.
  `[self]` matches at once; `[all 4]` sits in `MATCHMAKING` until the 120s
  reap. A shared `SocialPartyId` with `[self]` matched but split across two
  sessions.
- **Legacy party tickets match.** Four signed tickets sharing a party id and
  `partyPlayerIds=[all]`, each over its own WebSocket, produced `matched=4`
  and one shared `matchId`.

The real client keeps party matchmaking state in the member/party meta
(`Default:MatchmakingInfo_j`, `Default:PartyMatchmakingInfo_j`,
`Default:FortCommonMatchmakingData_j`); the EOS ticket body has no field for
that, which is why EOS cannot form a party.

### Remaining capture (EOS party only)

If EOS party support is wanted later, capture the real client's party-service
`PATCH`/member-meta bodies while the leader queues (`Default:MatchmakingState_s`,
`Default:MatchmakingResult_s`, `Default:MatchmakingInfoString_s`,
`Default:PartyMatchmakingInfo_j`, `Default:GameSessionKey_s`). The bot logs
its own (unset) values as `[MM PARTY META]` so the two can be diffed; the
`CustomRules.js` party block already logs this traffic. This is not needed for
the legacy party path, which already matches.

## Installation and validation

For a fresh installation, create a Python 3.11 virtual environment and install
`requirements.txt`. The party dependency's lxml version failed to build with
Python 3.14 on this machine. Independent commands can still load without the
party dependency; `/mmparty` reports a missing dependency without starting a run.

Party integration uses the [fortnitepy API](https://fortnitepy.readthedocs.io/en/stable/api.html).
Offline tests cover selection, reservations, teardown, and ticket composition.
Actual Fortnite party creation, group-ticket acceptance, and ranked matchmaking
still require a live test; offline tests do not establish server compatibility.
