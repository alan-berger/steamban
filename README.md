# steamban

[![Python](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)](#requirements)
[![Platform](https://img.shields.io/badge/platform-linux%20%7C%20windows%20%7C%20macos-lightgrey)](#requirements)
[![Steam Web API](https://img.shields.io/badge/Steam-Web%20API-171a21?logo=steam&logoColor=white)](https://steamcommunity.com/dev)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Last commit](https://img.shields.io/github/last-commit/alan-berger/steamban)](https://github.com/alan-berger/steamban/commits)

A command-line tool that checks a Steam Community profile, and its friends list if public, for **VAC bans**, **game bans**, **trade bans** and **community bans**. It can optionally go one level further and scan friends of friends.

It uses the official Steam Web API, needs only the Python standard library, and is a single file.

## Features

- Accepts SteamID64, Steam2 (`STEAM_0:X:Y`), Steam3 (`[U:1:N]`), custom URL names and full profile URLs, and several targets in one run
- Scans to three depths: the target only, the target plus friends (default), or friends of friends as well
- Filters by ban type (`--vac`, `--game`, `--trade`, `--community`), matching any or all of the selected types
- Flags friends whose most recent VAC/game ban came **after** the friendship began
- At depth 2, shows which of the target's friends link to each flagged friend-of-friend, and with `--by-friend` groups them under each source friend
- Produces coloured terminal tables, plus JSON and CSV export (to a file or stdout)
- Returns script-friendly exit codes, so it works in cron jobs and alerting pipelines
- Batches API calls (100 accounts per request), throttles them globally, and retries on 429/5xx errors with backoff
- Keeps the API key out of error messages and tracebacks

## Requirements

- Python 3.8 or later, with no third-party packages
- A Steam Web API key (free; see below)

## Getting a Steam Web API key

1. Sign in at <https://steamcommunity.com/dev/apikey>.
2. Enter a domain name. Steam doesn't verify it; it's only a label for the key, so use something you'll recognise later (e.g. `steamban-local`).
3. Agree to the terms and confirm with Steam Guard.

A standard user key gives read-only access to public data and is limited to **100,000 calls per day**. It can also cancel or decline *your own* trade offers, so treat it as a secret: never commit it, and revoke it if you think it has leaked.

Store it in a file only you can read:

```bash
mkdir -p ~/.config
echo 'YOUR32CHARHEXKEY' > ~/.config/steamban.key
chmod 600 ~/.config/steamban.key
```

The key can be supplied in three ways, checked in this order: `--key`, `--key-file`, or the `STEAM_API_KEY` environment variable. Avoid `--key`, because it leaves the key in shell history and the process list.

## Installation

```bash
git clone https://github.com/alan-berger/steamban.git
cd steamban
chmod +x steamban.py
```

## Usage

```bash
# Check a profile and its friends (all ban types)
./steamban.py --key-file ~/.config/steamban.key https://steamcommunity.com/id/someone/

# Target only, no friends list
./steamban.py --key-file ~/.config/steamban.key 76561197960287930 -d 0

# Only VAC bans
./steamban.py --key-file ~/.config/steamban.key someone --vac

# VAC or game bans, including friends of friends
./steamban.py --key-file ~/.config/steamban.key someone --vac --game -d 2

# Friends of friends grouped by which of the target's friends links them
./steamban.py --key-file ~/.config/steamban.key someone -d 2 --by-friend

# Accounts with BOTH a trade ban and a community ban
./steamban.py --key-file ~/.config/steamban.key someone --trade --community --match all

# Several targets, export everything to CSV
./steamban.py --key-file ~/.config/steamban.key STEAM_0:0:11101 [U:1:22202] --all --csv results.csv

# JSON to stdout for piping into jq
STEAM_API_KEY=... ./steamban.py someone -q --json - | jq '.[].summary'
```

### Example output

```
Target: ExamplePlayer (76561197960287930)
  https://steamcommunity.com/id/exampleplayer/
  Profile: public | created 2012-02-05
  Bans: no bans
  Friends list: public, 5 friends
  Friends with bans: 3 (VAC 1, game 1, trade 2, community 1); 1 banned after becoming friends

Friends with bans:
  SteamID64          Name       VAC  Game  Trade      Comm  Last ban  Friends since  Ban after?
  76561198000000000  PlayerOne  2    -     -          -     30d       2025-11-14     yes
  76561198000000003  PlayerTwo  -    1     probation  -     900d      2025-11-14     no
  76561198000000004  PlayerSix  -    -     banned     yes   -         2025-11-14     -
```

## Options

| Option | Description |
| --- | --- |
| `targets` | One or more profiles: SteamID64, Steam2, Steam3, custom URL name or profile URL |
| `-d`, `--depth {0,1,2}` | `0` target only, `1` plus friends (default), `2` plus friends of friends |
| `-a`, `--all` | List and export every account, not just matching ones |
| `-b`, `--by-friend` | At depth 2, group matching friends-of-friends under the target's friend(s) that link them |
| `--vac` | Filter: VAC bans |
| `--game` | Filter: developer-issued game bans |
| `--trade` | Filter: trade/economy bans (`banned` or `probation`) |
| `--community` | Filter: Steam Community bans |
| `--match {any,all}` | `any` (default): at least one selected type; `all`: every selected type |
| `--json FILE` | Write JSON results (`-` for stdout) |
| `--csv FILE` | Write CSV results (`-` for stdout) |
| `--key-file PATH` | File containing the API key |
| `--key KEY` | API key on the command line (not recommended) |
| `--workers N` | Parallel friend-list fetches at depth 2 (default 4) |
| `--no-color` | Disable ANSI colour (also respects `NO_COLOR`) |
| `-q`, `--quiet` | Suppress progress messages on stderr |
| `-V`, `--version` | Show version |

With no ban-type flags, every type is checked. In the tables, the selected types are coloured and any other bans on a matching account are dimmed, so you can still see them.

## Understanding the output

| Column | Meaning |
| --- | --- |
| **SteamID64** | The permanent account ID. Names and custom URLs change, but this doesn't. The profile is always at `https://steamcommunity.com/profiles/<SteamID64>`. |
| **Name** | The current display name (truncated to 24 characters, with control characters stripped). A name equal to the SteamID64 usually means it was never set. |
| **VAC** | Number of Valve Anti-Cheat bans: automated detection of known cheats in VAC-secured games. |
| **Game** | Number of developer-issued game bans (e.g. CS2 Overwatch, or third-party anti-cheat reported to Steam). |
| **Trade** | Economy ban status: `banned` (blocked from trading and the Community Market) or `probation` (a ban was lifted and the account is in a probation period). |
| **Comm** | Community ban: blocked from comments, groups, profile editing and similar features. |
| **Last ban** | Days since the **most recent** VAC or game ban. Steam doesn't date earlier bans, or trade and community bans at all. |
| **Friends since** | When the current friendship was created. It resets if the two accounts unfriend and re-add each other. |
| **Ban after?** | `yes` if the most recent VAC/game ban came after the friendship began, `no` if the account was already banned when friended, and `-` if there is no dated ban. The comparison is accurate to the day. |
| **Via (target's friends)** | (depth 2 only) How many of the target's friends link to this account, and their names, e.g. `2: PlayerOne, PlayerTwo`. Long lists are shortened with `+N`; the full list is in the JSON/CSV `via` and `via_names` fields. |

### Grouping by source friend (`--by-friend`)

At depth 2, `--by-friend` adds a section listing each of the target's friends who links to at least one matching friend-of-friend. Friends are ranked by how many matches they link to, with the share of their own friends list that represents and any bans they have themselves:

```
Friends-of-friends with bans, by source friend:
  PlayerOne (76561198000000000): 2 (50% of their 4 friends)  [VAC x2]
      76561198100000001  PlayerNine    VAC x1, last VAC/game ban 5 days ago (~2026-12-14)
      76561198100000003  PlayerTen     Game x1, last VAC/game ban 200 days ago (~2026-06-02)
  PlayerTwo (76561198000000002): 1 (33% of their 3 friends)
      76561198100000001  PlayerNine    VAC x1, last VAC/game ban 5 days ago (~2026-12-14)
```

A friend-of-friend linked by several friends appears under each of them. Accounts that are also direct friends of the target are listed as friends, not friends-of-friends. The percentage is based on the source friend's whole friends list, including the target and any mutual friends.

In the summary line, the per-type counts count **accounts**. One account can have several ban types, so the categories can add up to more than the total.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | No matching accounts found |
| `1` | At least one matching account found (target or friends) |
| `2` | Error (bad input, API failure, invalid key, unwritable output) |

This makes it easy to alert on, for example:

```bash
./steamban.py -q --key-file ~/.config/steamban.key someone --vac \
  || curl -d "VAC-banned friends found" https://ntfy.example.com/steam
```

## API usage and limits

| Depth | Approximate calls |
| --- | --- |
| `0` | 2–3 |
| `1` | 1 friend list, plus 2 per 100 friends |
| `2` | 1 per public friend, plus 2 per 100 unique friends of friends |

A target with 300 friends costs about 10 calls at depth 1. At depth 2, the same target can need several hundred calls. That's still well within the 100,000 calls a day limit, but keep it in mind for repeated or scheduled runs. Each run prints its total call count to stderr.

## Limitations

- **Private friends lists can't be enumerated.** Ban status is always public, so the target and every listed friend are still checked, but a private friends list stops the scan going deeper at that point.
- **Only the most recent ban is dated.** If an account has several VAC or game bans, only the latest one has a date, and that one date drives the "Ban after?" result.
- **Depth 2 is incomplete by nature.** Friends of friends are only discovered through friends whose lists are public.
- **Bans can be historical.** A ban can be over a decade old, so the dates matter as much as the counts.

## Responsible use

This tool only reads data that Steam makes public. Ban status is a fact about an account, not proof of anything about the person who owns it: accounts get compromised, sold and shared. Please don't use it to harass anyone, and follow the [Steam Web API Terms of Use](https://steamcommunity.com/dev/apiterms).

## Licence

Released under the [MIT License](LICENSE).

Not affiliated with or endorsed by Valve Corporation. Steam and the Steam logo are trademarks of Valve Corporation.
