# steamban

[![Python](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)](#requirements)
[![Platform](https://img.shields.io/badge/platform-linux%20%7C%20windows%20%7C%20macos-lightgrey)](#requirements)
[![Steam Web API](https://img.shields.io/badge/Steam-Web%20API-171a21?logo=steam&logoColor=white)](https://steamcommunity.com/dev)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Last commit](https://img.shields.io/github/last-commit/alan-berger/steamban)](https://github.com/alan-berger/steamban/commits)

A command-line tool that checks a Steam Community profile, and its friends list if public, for **VAC bans**, **game bans**, **trade bans** and **community bans**. It can optionally go one level further and scan friends of friends.

It uses the official Steam Web API, needs only the Python standard library, and is a single file. Results can also be saved as interactive D3 network-graph reports, with an index of every stored scan.

![Network graph report](docs/report-graph.png)

## Features

- Accepts SteamID64, Steam2 (`STEAM_0:X:Y`), Steam3 (`[U:1:N]`), custom URL names and full profile URLs, and several targets in one run
- Scans to three depths: the target only, the target plus friends (default), or friends of friends as well
- Filters by ban type (`--vac`, `--game`, `--trade`, `--community`), matching any or all of the selected types
- Flags friends whose most recent VAC/game ban came **after** the friendship began
- At depth 2, shows which of the target's friends link to each flagged friend-of-friend, and with `--by-friend` groups them under each source friend
- Produces coloured terminal tables, plus JSON and CSV export (to a file or stdout)
- With `--html`, stores an interactive network-graph report for each scan, plus an index page linking to them all
- `steamban-monitor.py` re-scans everything in the database from cron and sends an ntfy alert with ban counts and any new VAC bans since the last run
- With `--db`, keeps every scan in a SQLite database and builds a merged network graph across all of them, so scanning yourself and then a friend joins both networks through the people you share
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

# Store an interactive network-graph report and update the results index
./steamban.py --key-file ~/.config/steamban.key someone -d 2 --html ~/steamban-results

# Also record the scan in a database and rebuild the merged network graph
./steamban.py --key-file ~/.config/steamban.key someone -d 2 --html ~/steamban-results --db ~/.local/share/steamban.db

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
| `targets` | One or more profiles: SteamID64, Steam2, Steam3, custom URL name or profile URL. Can be omitted with `--db` and `--html` to just rebuild the pages |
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
| `--html DIR` | Store an interactive D3 network-graph report for each target in `DIR`, and rebuild `DIR/index.html` |
| `--d3-src URL` | Where report pages load D3 from (default: jsDelivr, pinned to 7.9.2 with SRI) |
| `--db FILE` | Store results in a SQLite database; with `--html`, also build `DIR/network.html` from every scan in it |
| `--key-file PATH` | File containing the API key |
| `--key KEY` | API key on the command line (not recommended) |
| `--workers N` | Parallel friend-list fetches at depth 2 (default 4) |
| `--no-color` | Disable ANSI colour (also respects `NO_COLOR`) |
| `-q`, `--quiet` | Suppress progress messages on stderr |
| `-V`, `--version` | Show version |

With no ban-type flags, every type is checked. In the tables, the selected types are coloured and any other bans on a matching account are dimmed, so you can still see them.

## HTML reports

```bash
./steamban.py --key-file ~/.config/steamban.key someone -d 2 --html ~/steamban-results
```

Each run with `--html` adds a timestamped report for every target and regenerates the index from all the stored data. Older reports are kept, so you can compare scans of the same account over time.

```
steamban-results/
├── index.html                                   every stored scan, newest first
├── assets/                                      stylesheet and scripts, rewritten each run
├── reports/76561197960287930-20261219T154015Z.html
└── data/76561197960287930-20261219T154015Z.json raw graph data for that report
```

The index lists each scan by **SteamID64** and **display name** (both link to the report), along with the target's bans, the depth, the ban-type filter and the match counts. A filter box narrows the list by name or ID. The index is rebuilt from `data/*.json`, so you can delete a scan by removing its `.json` and `.html` files; the next run will update the index.

### What a report shows

- **Graph.** The target is at the centre, connected to each friend. At depth 2, matching friends-of-friends are connected to every friend who links to them, and links between the target's own friends are drawn faintly. Groups of friends who share contacts therefore form visible clusters.
- **Colours** show the ban type (VAC, game, trade, community). Grey means no ban, or a ban type that isn't currently highlighted. A white ring means the account was banned after the friendship began.
- **Percentage inside a node** is the share of that account's own friends who have a highlighted ban, e.g. `12%` = 12% of their friends are flagged. It follows the ban-type checkboxes (tick only VAC to see the VAC-banned share). It's drawn at the same scale as the node, so it appears once you zoom in far enough to read it, and grows as you zoom further. It's only shown for accounts whose friends list was actually fetched: the target and, at depth 2, friends with public lists. For everyone else the full list isn't known, so there's no honest denominator.
- **Size** shows the relationship: large for the target, medium for friends (bigger the more matching friends-of-friends they link to), small for friends-of-friends (bigger the more of the target's friends link to them).
- **Controls.** Toggle which ban types are highlighted, hide unflagged accounts, friends-of-friends or mutual links, search by name or SteamID64, fit the graph to the view, and pause the layout.
- **Interaction.** Hover a node for a summary. Click it to see its details, a Steam profile link and its connections (which friends it was reached through, or which friends-of-friends it links to); everything else is dimmed. Drag nodes to move them, scroll to zoom, and drag the background to pan.
- **Table.** A sortable list of every highlighted account, including a "Friends flagged" column (share and count). Sorting by it finds the accounts with the most flagged friends. Clicking a row selects that account in the graph.

Reports include the target, all of its friends, and the friends-of-friends that match the ban-type filter (all of them with `--all`). At depth 2 a large account can produce several thousand nodes; the graph is drawn on a canvas, so that stays responsive.

### Viewing and hosting

Open `index.html` directly from disk, or serve the directory with any static web server. The pages never put Steam-supplied text into HTML (display names are inserted as plain text) and use no inline scripts or styles, so they work under a strict Content Security Policy. For example, with nginx:

```nginx
location /steamban/ {
    alias /srv/steamban-results/;
    auth_basic           "steamban";
    auth_basic_user_file /etc/nginx/.htpasswd-steamban;
    add_header Content-Security-Policy "default-src 'none'; script-src 'self' https://cdn.jsdelivr.net; style-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" always;
    add_header Referrer-Policy "no-referrer" always;
}
```

D3 is loaded from jsDelivr and pinned with a Subresource Integrity hash. To self-host it instead, for offline use or to tighten `script-src` to `'self'`, download it into the assets folder. Files you add there are left alone. Then point reports at it (the path is relative to `reports/`):

```bash
curl -o ~/steamban-results/assets/d3.min.js https://cdn.jsdelivr.net/npm/d3@7.9.2/dist/d3.min.js
./steamban.py ... --html ~/steamban-results --d3-src ../assets/d3.min.js
```

The `data/*.json` files store the graph (nodes and links) and are a different format from `--json` output.

## Merged network (`--db`)

Each report covers one scan. With `--db`, every scan is also recorded in a SQLite database (Python's built-in `sqlite3`, so still no dependencies). When `--html` is given as well, a merged `network.html` is built from the whole database and linked from the index.

```bash
DB=~/.local/share/steamban.db
OUT=~/steamban-results

./steamban.py --key-file ~/.config/steamban.key me       -d 2 --html $OUT --db $DB
./steamban.py --key-file ~/.config/steamban.key a-friend -d 2 --html $OUT --db $DB

# Rebuild the pages from the database without scanning (no API key needed)
./steamban.py --html $OUT --db $DB
```

Accounts are matched by SteamID64, so scans join wherever they overlap. In the merged graph, every scanned account is a hub. Friends you share with a scanned friend sit between the two hubs, and that friend's own circle extends from their hub. Nodes and their side panels show which scanned accounts each friend belongs to, when each friendship started, and how many friends each hub shares with the others.

To keep the graph readable, it includes:

- every scanned account,
- every friend of a scanned account,
- every **banned** account that is friends with one of those.

Unbanned friends-of-friends stay in the database but aren't drawn. All ban types are included regardless of the run's `--vac`/`--game`/... filter; use the checkboxes on the page to choose which are highlighted.

### What the database stores

The database holds the latest state only, not history:

| Table | Contents |
| --- | --- |
| `scans` | Which account was scanned, when, at what depth, and which HTML report it produced |
| `accounts` | Latest display name, profile visibility, ban state (with the last VAC/game ban stored as an absolute date), and friends-list status for every account seen |
| `friendships` | One row per friendship (stored once per pair), with the friendship date and when it was last seen |

Every public friends list fetched replaces that account's previous friendships, so someone who has since unfriended an account drops out of the graph. The scan filter (`--vac` etc.) doesn't affect what is stored: every account a scan sees is recorded.

Each scan is one transaction, so an interrupted run leaves the database unchanged. Scans made before `--db` was used can't be imported, because the stored reports don't contain complete friends lists. Re-scan those accounts with `--db` instead.

Data in the merged graph can come from scans days or weeks apart. Each node's panel shows "Data from" (when that account was last updated), and each scanned account shows when it was last scanned.

**Keep the database file outside any directory you serve over the web.** It contains the full stored friendship graph, not just the pruned view in the pages.

## Monitoring and alerts (`steamban-monitor.py`)

`steamban-monitor.py` is a companion script for cron. It re-scans every account in a `--db` database with fresh API calls and sends one [ntfy](https://ntfy.sh) notification summarising flagged accounts. Bans that have appeared since the previous run are called out separately. It needs `steamban.py` in the same directory.

It assumes the **first account ever scanned into the database is you**, and every other scanned account is one of your direct friends. So set it up by scanning yourself first, then any friends you want to keep an eye on:

```bash
./steamban.py --key-file ~/.config/steamban.key me       -d 2 --db ~/.local/share/steamban.db
./steamban.py --key-file ~/.config/steamban.key a-friend -d 2 --db ~/.local/share/steamban.db
```

Then run the monitor, by hand first with `--dry-run` to see the message:

```bash
./steamban-monitor.py --db ~/.local/share/steamban.db --key-file ~/.config/steamban.key \
  --ntfy https://ntfy.example.com/steamban --ntfy-token-file ~/.config/ntfy.token --dry-run
```

### What the notification contains

```
Title: steamban: 3 new VAC bans (2 among your friends)

Your friends: 23 of 300 flagged
  VAC 14 · Game 8 · Trade 1 · Community 0
Friends of friends: 504 of 5,286 flagged
  VAC 307 · Game 132 · Trade 65 · Community 31
Scanned friends (21):
  MyFriend: 3 of 264 friends flagged
    VAC 2 · Game 1 · Trade 0 · Community 0
  No flagged friends: 8 - PlayerA (24), PlayerB (12), PlayerC (10), PlayerD (9) +4
  Friends list private: 12 - PlayerE, PlayerF, PlayerG, PlayerH +8

NEW VAC BANS since 2026-12-22 (3):
  PlayerOne (76561198000000000) - your friend since 2023-04-06, VAC x1
  PlayerTwo (76561198000000042) - your friend since 2020-08-25, VAC x2
  PlayerSix (76561198000010000) - friend of PlayerTen, PlayerNine, VAC x1
Other new bans: game 1

2 accounts re-scanned, 662 API calls.
```

- **Counts** cover your friends, your friends' friends (as far as public friends lists reveal them), and each scanned friend's own friends. Each is broken down by ban type, and an account with several ban types counts once in "flagged".
- **Scanned friends** with flagged friends get a full breakdown. The rest are summarised in two lines, so the notification stays readable with many scanned friends: those with no flagged friends (with their friend counts), and those whose friends list is private. A private list can't be counted, because the only friendships known for that account are ones seen in other people's lists.
- **New VAC bans** cover accounts that gained a first VAC ban or an additional one since the last run, anywhere within two friendships of a scanned account. Each one is labelled with how it connects to you. Up to 15 are listed, then a "+N more" line.
- **Other new bans** gives counts for new game bans, new trade bans and new community bans.
- **Priority:** high (4) if a new VAC ban is one of your direct friends; default (3) for other new bans; low (2) when nothing is new. Tapping the notification opens `--click`, e.g. your `network.html`.

"New" means compared with the ban state saved at the end of the previous monitor run. The first run compares against your last manual scan instead. Accounts seen for the first time only count as newly VAC-banned if Steam dates their ban on or after that point. Trade and community bans carry no date, so those are only reported as new for accounts that were already known.

The saved state is only updated **after** the notification is delivered. If ntfy is unreachable, the run exits with status 2 and the same new bans are reported again next time. If every re-scan fails (Steam down, bad key), the monitor sends a "monitor run failed" alert, and changes nothing.

### Options

| Option | Description |
| --- | --- |
| `--db FILE` | The steamban database (required) |
| `--ntfy URL` | Full ntfy topic URL (required unless `--dry-run`) |
| `--ntfy-token-file PATH` | ntfy access token file (or set `NTFY_TOKEN`) |
| `--click URL` | URL opened when the notification is tapped |
| `--notify {always,new-bans,new-vac}` | Send every run (default), only when anything new is banned, or only for new VAC bans. Failures are always sent |
| `--key-file`, `--key` | Steam Web API key, as for `steamban.py` (or set `STEAM_API_KEY`) |
| `-d`, `--depth {1,2}` | Re-scan depth (default 2) |
| `--html DIR` | Also rebuild `DIR/network.html` and `DIR/index.html` |
| `--reports` | With `--html`, also write a per-scan report for each account re-scanned (off by default, to keep the index from filling with one report per run) |
| `--dry-run` | Print the message instead of sending it; don't update the saved state |
| `--no-refresh` | Report on stored data without re-scanning (no API calls, saved state not updated) |

Exit status: `0` no new VAC bans, `1` new VAC bans, `2` error.

### Scheduling

Use absolute paths, because cron doesn't run your shell profile:

```cron
# Daily at 06:17
17 6 * * * /usr/bin/python3 /opt/steamban/steamban-monitor.py --db /home/alan/.local/share/steamban.db --key-file /home/alan/.config/steamban.key --ntfy https://ntfy.example.com/steamban --ntfy-token-file /home/alan/.config/ntfy.token --html /opt/website/webroot/vs/steamban-results --click https://example.com/vs/steamban-results/network.html -q
```

Runs can't overlap. A lock file next to the database makes a second run exit if the previous one is still going. A depth-2 re-scan costs roughly one API call per public friends list plus a few per hundred accounts, so a few hundred to a couple of thousand calls per run. Even several runs a day stay far inside Steam's 100,000 calls a day.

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

This tool only reads data that Steam makes public. Stored HTML reports still collect other people's SteamIDs, display names and ban status in one place, and the `--db` database builds up a picture of who is friends with whom over time. Keep both private (put authentication in front of the results directory if you serve it, and keep the database out of the web root) and out of version control. To remove everything stored, delete the database file and the results directory. Ban status is a fact about an account, not proof of anything about the person who owns it: accounts get compromised, sold and shared. Please don't use it to harass anyone, and follow the [Steam Web API Terms of Use](https://steamcommunity.com/dev/apiterms).

## Licence

Released under the [MIT License](LICENSE).

Not affiliated with or endorsed by Valve Corporation. Steam and the Steam logo are trademarks of Valve Corporation.
