#!/usr/bin/env python3
"""
steamban-monitor.py - re-scan every account in a steamban database and send an
ntfy summary of flagged accounts, highlighting bans that are new since the
previous monitor run. Designed to be run from cron.

Assumptions (from how steamban is used):
  * the FIRST account ever scanned into the database is the owner (you);
  * every other scanned account is one of your direct friends.

Each run:
  1. re-scans every scanned account with fresh API calls (depth 2 by default)
     and stores the results in the database, exactly as `steamban.py --db` does;
  2. counts flagged accounts by ban type among your friends, your friends'
     friends, and each scanned friend's friends;
  3. compares ban state with the previous monitor run to find new bans;
  4. sends one ntfy notification; only after it is delivered is the current
     state saved as the baseline for the next run, so a failed delivery means
     the same new bans are reported again next time rather than lost.

Needs steamban.py in the same directory. Standard library only.

Exit status: 0 = no new VAC bans, 1 = new VAC bans found, 2 = error.
"""

from __future__ import annotations

import argparse
import os
import posixpath
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Set, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import steamban as sb  # noqa: E402

try:
    import fcntl
except ImportError:  # Windows: no overlapping-run lock
    fcntl = None

__version__ = "1.1.0"

TYPES = ("vac", "game", "trade", "community")
LABEL = {"vac": "VAC", "game": "Game", "trade": "Trade", "community": "Community"}
MAX_LISTED = 15  # keep messages well inside ntfy's 4096-byte message limit

BASELINE_SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_baseline (
  steamid          TEXT PRIMARY KEY,
  vac_bans         INTEGER NOT NULL,
  game_bans        INTEGER NOT NULL,
  economy_ban      TEXT    NOT NULL,
  community_banned INTEGER NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str, quiet: bool) -> None:
    if not quiet:
        print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Database reads
# --------------------------------------------------------------------------- #

def hubs_in_order(conn) -> List[str]:
    """Scanned accounts, oldest first: [owner, friend, friend, ...]."""
    return [r[0] for r in conn.execute(
        "SELECT target FROM scans GROUP BY target ORDER BY MIN(id)")]


def load_state(conn) -> Dict[str, dict]:
    out = {}
    for sid, name, vac, game, econ, comm, last_ban, flist in conn.execute(
            "SELECT steamid, name, vac_bans, game_bans, economy_ban, community_banned, "
            "last_ban_date, friends_list FROM accounts"):
        out[sid] = {"name": name or "", "vac": vac or 0, "game": game or 0,
                    "trade": econ or "none", "community": bool(comm), "last_ban": last_ban,
                    "friends_list": flist}
    return out


def load_baseline(conn) -> Tuple[Optional[Dict[str, dict]], Optional[str]]:
    rows = conn.execute("SELECT steamid, vac_bans, game_bans, economy_ban, community_banned "
                        "FROM monitor_baseline").fetchall()
    if not rows:
        return None, None
    when = conn.execute("SELECT value FROM meta WHERE key = 'monitor_last_run'").fetchone()
    return ({sid: {"vac": v, "game": g, "trade": e, "community": bool(c)}
             for sid, v, g, e, c in rows}, when[0] if when else None)


def save_baseline(conn, when: str) -> None:
    with conn:
        conn.execute("DELETE FROM monitor_baseline")
        conn.execute("INSERT INTO monitor_baseline "
                     "SELECT steamid, vac_bans, game_bans, economy_ban, community_banned "
                     "FROM accounts")
        conn.execute("INSERT INTO meta (key, value) VALUES ('monitor_last_run', ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (when,))


def load_adj(conn) -> Dict[str, Dict[str, Optional[str]]]:
    adj: Dict[str, Dict[str, Optional[str]]] = {}
    for a, b, since in conn.execute("SELECT a, b, friend_since FROM friendships"):
        adj.setdefault(a, {})[b] = since
        adj.setdefault(b, {})[a] = since
    return adj


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #

def has(st: dict, t: str) -> bool:
    if t == "trade":
        return st["trade"] not in ("none", "")
    return bool(st[t])


def breakdown(ids: Set[str], state: Dict[str, dict]) -> dict:
    known = [state[s] for s in ids if s in state]
    return {"total": len(ids),
            "flagged": sum(1 for st in known if any(has(st, t) for t in TYPES)),
            **{t: sum(1 for st in known if has(st, t)) for t in TYPES}}


def new_bans(scope: Set[str], state: Dict[str, dict], baseline: Dict[str, dict],
             baseline_date: Optional[str]) -> Dict[str, List[str]]:
    """Accounts in scope with a ban type they didn't have (or more VAC/game bans
    than they had) at the baseline. Accounts not seen at the baseline count only
    if their most recent VAC/game ban is dated on or after the baseline; trade and
    community bans carry no date, so those can't be judged for new accounts."""
    found: Dict[str, List[str]] = {t: [] for t in TYPES}
    for sid in scope:
        cur = state.get(sid)
        if not cur:
            continue
        old = baseline.get(sid)
        if old is not None:
            if cur["vac"] > old["vac"]:
                found["vac"].append(sid)
            if cur["game"] > old["game"]:
                found["game"].append(sid)
            if has(cur, "trade") and cur["trade"] != old["trade"] and cur["trade"] == "banned":
                found["trade"].append(sid)
            if cur["community"] and not old["community"]:
                found["community"].append(sid)
        elif baseline_date and cur["last_ban"] and cur["last_ban"] >= baseline_date[:10]:
            if cur["vac"]:
                found["vac"].append(sid)
            elif cur["game"]:
                found["game"].append(sid)
    return found


# --------------------------------------------------------------------------- #
# Message
# --------------------------------------------------------------------------- #

def fmt_counts(b: dict) -> str:
    return " · ".join(f"{LABEL[t]} {b[t]:,}" for t in TYPES)


def build_message(owner: str, friend_hubs: List[str], state, adj, found, baseline_date,
                  first_run: bool, failed: List[str], api_calls: int) -> Tuple[str, str, int, str]:
    name = lambda sid: (state.get(sid, {}).get("name") or sid)
    owner_friends = set(adj.get(owner, {})) - {owner}
    fof: Set[str] = set()
    for f in owner_friends:
        fof.update(adj.get(f, {}))
    fof -= owner_friends | {owner}

    def relation(sid: str) -> str:
        if sid in owner_friends:
            since = adj[owner].get(sid)
            return "your friend" + (f" since {since}" if since else "")
        via = sorted((name(f) for f in owner_friends if sid in adj.get(f, {})), key=str.lower)
        if via:
            more = f" +{len(via) - 2}" if len(via) > 2 else ""
            return "friend of " + ", ".join(via[:2]) + more
        hubs = [name(h) for h in friend_hubs if any(sid in adj.get(x, {}) for x in adj.get(h, {}))]
        return ("friend-of-friend of " + ", ".join(hubs[:2])) if hubs else "in your network"

    lines = []
    b = breakdown(owner_friends, state)
    lines += [f"Your friends: {b['flagged']:,} of {b['total']:,} flagged", f"  {fmt_counts(b)}"]
    b = breakdown(fof, state)
    lines += [f"Friends of friends: {b['flagged']:,} of {b['total']:,} flagged", f"  {fmt_counts(b)}"]
    if friend_hubs:
        # Only scanned friends with flagged friends get a breakdown; the rest are
        # summarised, to keep the notification readable with many scanned friends.
        lines.append(f"Scanned friends ({len(friend_hubs)}):")
        clean, private = [], []
        for h in friend_hubs:
            b = breakdown(set(adj.get(h, {})) - {h}, state)
            is_private = state.get(h, {}).get("friends_list") != "public"
            if b["flagged"]:
                note = (f" (list private; {b['total']:,} friendships seen via other lists)"
                        if is_private else "")
                lines.append(f"  {name(h)}: {b['flagged']:,} of {b['total']:,} friends flagged{note}")
                lines.append(f"    {fmt_counts(b)}")
            elif is_private:
                private.append(name(h))
            else:
                clean.append(f"{name(h)} ({b['total']:,})")

        def some(names: List[str]) -> str:
            return ", ".join(names[:4]) + (f" +{len(names) - 4}" if len(names) > 4 else "")
        if clean:
            lines.append(f"  No flagged friends: {len(clean)} - {some(clean)}")
        if private:
            lines.append(f"  Friends list private: {len(private)} - {some(private)}")
    lines.append("")

    vac = sorted(found["vac"], key=lambda s: (s not in owner_friends, name(s).lower()))
    since = f" since {baseline_date[:10]}" if baseline_date else ""
    if vac:
        lines.append(f"NEW VAC BANS{since} ({len(vac)}):")
        for sid in vac[:MAX_LISTED]:
            st = state[sid]
            lines.append(f"  {name(sid)} ({sid}) - {relation(sid)}, VAC x{st['vac']}")
        if len(vac) > MAX_LISTED:
            lines.append(f"  +{len(vac) - MAX_LISTED} more")
    else:
        lines.append(f"No new VAC bans{since}.")
    others = {t: len(found[t]) for t in ("game", "trade", "community") if found[t]}
    if others:
        lines.append("Other new bans: " + ", ".join(f"{LABEL[t].lower()} {n}" for t, n in others.items()))
    if first_run:
        lines.append("(First monitor run: compared against your last manual scans.)")
    if failed:
        lines.append("")
        lines.append("Scan failed for: " + ", ".join(failed) + " (data for those is from earlier scans)")
    lines.append("")
    lines.append(f"{len(friend_hubs) + 1} accounts re-scanned, {api_calls:,} API calls." if api_calls
                 else "No re-scan (--no-refresh): figures are from the stored scans.")

    vac_friends = sum(1 for s in vac if s in owner_friends)
    if vac:
        title = (f"steamban: {len(vac)} new VAC ban{'s' if len(vac) != 1 else ''}"
                 + (f" ({vac_friends} among your friends)" if vac_friends else ""))
        priority, tags = (4, "rotating_light") if vac_friends else (3, "warning")
    elif others:
        title, priority, tags = "steamban: new non-VAC bans", 3, "warning"
    else:
        title, priority, tags = "steamban: no new bans", 2, "white_check_mark"
    if failed:
        tags += ",x"
    return title, "\n".join(lines), priority, tags


# --------------------------------------------------------------------------- #
# ntfy
# --------------------------------------------------------------------------- #

def ntfy_send(url: str, title: str, body: str, priority: int, tags: str,
              token: Optional[str], click: Optional[str], timeout: float = 20) -> None:
    headers = {"Title": title.encode("ascii", "replace").decode("ascii"),
               "Priority": str(priority), "Tags": tags,
               "Content-Type": "text/plain; charset=utf-8",
               "User-Agent": f"steamban-monitor/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if click:
        headers["Click"] = click
    last: Optional[Exception] = None
    for attempt in range(3):
        try:
            with urlopen(Request(url, data=body.encode("utf-8"), headers=headers, method="POST"),
                         timeout=timeout) as resp:
                resp.read()
            return
        except HTTPError as e:
            if e.code in (401, 403, 404):
                raise RuntimeError(f"ntfy rejected the message: HTTP {e.code} "
                                   "(check the topic URL and token)") from None
            last = e
        except (URLError, TimeoutError, ConnectionError) as e:
            last = e
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"ntfy unreachable: {getattr(last, 'reason', last)}")


def read_secret(path: Optional[str], env: str) -> Optional[str]:
    if path:
        with open(os.path.expanduser(path), encoding="utf-8") as fh:
            return fh.read().strip() or None
    return os.environ.get(env) or None


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Re-scan every account in a steamban database and send an ntfy summary, "
                    "highlighting bans that are new since the previous run.",
        epilog="Exit status: 0 no new VAC bans, 1 new VAC bans found, 2 error.")
    ap.add_argument("--db", required=True, metavar="FILE", help="steamban SQLite database")
    ap.add_argument("--ntfy", metavar="URL",
                    help="full ntfy topic URL, e.g. https://ntfy.example.com/steamban")
    ap.add_argument("--ntfy-token-file", metavar="PATH",
                    help="file containing an ntfy access token (or set NTFY_TOKEN)")
    ap.add_argument("--click", metavar="URL",
                    help="URL opened when the notification is tapped (e.g. your network.html)")
    ap.add_argument("--notify", choices=("always", "new-bans", "new-vac"), default="always",
                    help="when to send: every run (default), only if any new ban, "
                         "or only if a new VAC ban")
    ap.add_argument("--key-file", metavar="PATH", help="Steam Web API key file")
    ap.add_argument("--key", help="Steam Web API key (prefer --key-file or STEAM_API_KEY)")
    ap.add_argument("-d", "--depth", type=int, choices=(1, 2), default=2,
                    help="re-scan depth (default 2)")
    ap.add_argument("--workers", type=int, default=4, help="parallel friend-list fetches")
    ap.add_argument("--html", metavar="DIR",
                    help="also rebuild DIR/network.html and DIR/index.html")
    ap.add_argument("--reports", action="store_true",
                    help="with --html, also write a per-scan report for every account re-scanned")
    ap.add_argument("--d3-src", metavar="URL", default=sb.D3_CDN,
                    help="as for steamban.py --d3-src")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the message instead of sending it, and don't update the baseline")
    ap.add_argument("--no-refresh", action="store_true",
                    help="skip the re-scan and report on the data already stored "
                         "(no API calls; implies the baseline is not updated)")
    ap.add_argument("-q", "--quiet", action="store_true", help="no progress output on stderr")
    ap.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    for attr in ("db", "html", "key_file", "ntfy_token_file"):
        if getattr(args, attr):
            setattr(args, attr, os.path.expanduser(getattr(args, attr)))
    if not args.ntfy and not args.dry_run:
        ap.error("--ntfy URL is required unless --dry-run is given")
    if not os.path.exists(args.db):
        print(f"error: {args.db} not found - scan yourself first with steamban.py --db", file=sys.stderr)
        return 2

    # One run at a time: a slow depth-2 run must not overlap the next cron tick.
    lock = None
    if fcntl:
        lock = open(args.db + ".lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("error: another steamban-monitor run is in progress", file=sys.stderr)
            return 2

    try:
        return run(args)
    finally:
        if lock:
            lock.close()  # releases the flock on every exit path


def run(args) -> int:
    try:
        token = read_secret(args.ntfy_token_file, "NTFY_TOKEN")
    except OSError as e:
        print(f"error: can't read ntfy token file: {e}", file=sys.stderr)
        return 2

    def alert_error(msg: str) -> int:
        print(f"error: {msg}", file=sys.stderr)
        if args.ntfy and not args.dry_run:
            try:
                ntfy_send(args.ntfy, "steamban: monitor run failed", msg, 4, "x", token, args.click)
            except RuntimeError as e:
                print(f"error: {e}", file=sys.stderr)
        return 2

    conn = sb.db_open(args.db)
    try:
        conn.executescript(BASELINE_SCHEMA)
        return run_with_db(args, conn, token, alert_error)
    finally:
        conn.close()


def run_with_db(args, conn, token, alert_error) -> int:
    hubs = hubs_in_order(conn)
    if not hubs:
        return alert_error(f"no scans in {args.db} - scan yourself first with steamban.py --db")
    owner, friend_hubs = hubs[0], hubs[1:]

    baseline, baseline_date = load_baseline(conn)
    first_run = baseline is None
    if first_run:
        # Compare against what the manual scans recorded.
        baseline = {sid: {k: st[k] for k in TYPES} for sid, st in load_state(conn).items()}
        row = conn.execute("SELECT MAX(started_at) FROM scans").fetchone()
        baseline_date = row[0] if row else None

    failed: List[str] = []
    api_calls = 0
    if not args.no_refresh:
        try:
            api = sb.SteamAPI(sb.load_key(args))
        except OSError as e:
            return alert_error(f"can't read Steam API key file: {e}")
        bf = sb.BanFilter([], "any")
        d3_sri = sb.D3_CDN_SRI if args.d3_src == sb.D3_CDN else None
        if args.html and args.reports:
            sb.write_assets(args.html)
        for hub in hubs:
            label = hub
            try:
                started = now_iso()
                players = sb.scan(api, hub, args.depth, args.workers, args.quiet)
                label = players[hub].name or hub
                report = None
                if args.html and args.reports:
                    for p in players.values():
                        p.matched = bf(p)
                        p.via_names = [players[s].name for s in p.via]
                    data = sb.graph_data(players, hub, args.depth, bf, False)
                    sb.write_html_report(args.html, data, args.d3_src, d3_sri)
                    report = data["_basename"]
                sb.db_store_scan(conn, players, hub, args.depth, started, report)
            except sb.SteamAPIError as e:
                log(f"[{hub}] scan failed: {e}", args.quiet)
                failed.append(label)
        api_calls = api.calls
        if len(failed) == len(hubs):
            return alert_error("every re-scan failed - Steam API unreachable or key invalid? "
                               "Nothing was updated.")

    state = load_state(conn)
    adj = load_adj(conn)
    scope: Set[str] = set(hubs)
    for h in hubs:
        for f in adj.get(h, {}):
            scope.add(f)
            scope.update(adj.get(f, {}))
    found = new_bans(scope, state, baseline, baseline_date)
    title, body, priority, tags = build_message(owner, friend_hubs, state, adj, found,
                                                baseline_date, first_run, failed, api_calls)

    if args.html:
        try:
            net_src = args.d3_src
            if "://" not in net_src and not net_src.startswith("/"):
                net_src = posixpath.normpath(posixpath.join("reports", net_src))
            sb.write_assets(args.html)
            sb.write_network(args.html, sb.network_data(conn),
                             net_src, sb.D3_CDN_SRI if args.d3_src == sb.D3_CDN else None)
            sb.rebuild_index(args.html)
        except OSError as e:
            log(f"warning: couldn't update HTML in {args.html}: {e}", args.quiet)

    any_new = any(found[t] for t in TYPES)
    send = (args.notify == "always" or (args.notify == "new-bans" and any_new)
            or (args.notify == "new-vac" and found["vac"]) or bool(failed))
    if args.dry_run:
        print(f"Title: {title}\nPriority: {priority}\nTags: {tags}\n\n{body}")
    elif send:
        try:
            ntfy_send(args.ntfy, title, body, priority, tags, token, args.click)
            log("ntfy: sent", args.quiet)
        except RuntimeError as e:
            print(f"error: {e} - baseline not updated, these bans will be reported again "
                  "next run", file=sys.stderr)
            return 2
    else:
        log("ntfy: nothing to report under --notify " + args.notify, args.quiet)

    if not args.dry_run and not args.no_refresh:
        save_baseline(conn, now_iso())
    return 1 if found["vac"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
