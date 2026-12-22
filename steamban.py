#!/usr/bin/env python3
"""
steamban.py - check a Steam Community profile, and its friends list if public,
for VAC bans, game bans, trade (economy) bans and community bans.

Needs a Steam Web API key (https://steamcommunity.com/dev/apikey), supplied via
--key-file, the STEAM_API_KEY environment variable, or --key. --key leaves the
key in shell history and the process list, so prefer the other two.

Targets can be any of:
    76561197960287930                         SteamID64
    STEAM_0:0:11101                           Steam2 ID
    [U:1:22202]                               Steam3 ID
    gabelogannewell                           vanity name
    https://steamcommunity.com/id/<vanity>/   profile URL
    https://steamcommunity.com/profiles/<id>/ profile URL

Ban-type filters (combine freely; default is every type):
    --vac  --game  --trade  --community
    --match any   account has at least one of the selected types (default)
    --match all   account has every selected type

Exit status: 0 = no matching accounts, 1 = at least one match, 2 = error.

Standard library only. Python 3.8+.
"""

from __future__ import annotations

import argparse
import csv
import html
import io
import json
import os
import posixpath
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

__version__ = "1.5.0"

API_BASE = "https://api.steampowered.com"
STEAMID64_BASE = 76561197960265728
USER_AGENT = f"steamban/{__version__}"
DAY = 86400


# --------------------------------------------------------------------------- #
# Steam Web API client
# --------------------------------------------------------------------------- #

class SteamAPIError(Exception):
    pass


def chunked(items: List[str], size: int) -> Iterable[List[str]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


class SteamAPI:
    """Thin, rate-limited wrapper around the handful of ISteamUser calls we need."""

    def __init__(self, key: str, timeout: float = 15.0, retries: int = 4,
                 min_interval: float = 0.05):
        self.key = key
        self.timeout = timeout
        self.retries = retries
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last = 0.0
        self.calls = 0

    def _throttle(self) -> None:
        # Global spacing between requests across all worker threads.
        with self._lock:
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1

    def _get(self, method: str, allow_401: bool = False, **params) -> Optional[dict]:
        query = urlencode({**params, "key": self.key, "format": "json"})
        url = f"{API_BASE}/{method}/?{query}"
        delay = 1.0
        for attempt in range(self.retries + 1):
            self._throttle()
            try:
                req = Request(url, headers={"User-Agent": USER_AGENT,
                                            "Accept": "application/json"})
                with urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read()
                return json.loads(body) if body.strip() else {}
            except HTTPError as e:
                # Errors are re-raised "from None" so the URL (which carries
                # the key) never ends up in a traceback.
                if e.code == 401 and allow_401:
                    return None  # GetFriendList: friends list not public
                if e.code in (401, 403):
                    raise SteamAPIError(
                        f"{method}: HTTP {e.code} - is the API key valid?") from None
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(float(ra) if ra and ra.isdigit() else delay)
                    delay = min(delay * 2, 30)
                    continue
                raise SteamAPIError(f"{method}: HTTP {e.code} {e.reason}") from None
            except (URLError, TimeoutError, ConnectionError) as e:
                if attempt < self.retries:
                    time.sleep(delay)
                    delay = min(delay * 2, 30)
                    continue
                raise SteamAPIError(
                    f"{method}: network error: {getattr(e, 'reason', e)}") from None
            except json.JSONDecodeError:
                raise SteamAPIError(f"{method}: response was not valid JSON") from None
        raise SteamAPIError(f"{method}: gave up after {self.retries} retries")

    def resolve_vanity(self, name: str) -> Optional[str]:
        data = self._get("ISteamUser/ResolveVanityURL/v1", vanityurl=name) or {}
        r = data.get("response", {})
        return r.get("steamid") if r.get("success") == 1 else None

    def player_summaries(self, ids: List[str]) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for chunk in chunked(ids, 100):
            data = self._get("ISteamUser/GetPlayerSummaries/v2",
                             steamids=",".join(chunk)) or {}
            for p in data.get("response", {}).get("players", []):
                out[p["steamid"]] = p
        return out

    def player_bans(self, ids: List[str]) -> Dict[str, dict]:
        out: Dict[str, dict] = {}
        for chunk in chunked(ids, 100):
            data = self._get("ISteamUser/GetPlayerBans/v1",
                             steamids=",".join(chunk)) or {}
            for p in data.get("players", []):
                out[p["SteamId"]] = p
        return out

    def friend_list(self, steamid: str) -> Optional[List[dict]]:
        """List of friends, or None if the friends list isn't public."""
        data = self._get("ISteamUser/GetFriendList/v1", allow_401=True,
                         steamid=steamid, relationship="friend")
        if data is None:
            return None
        return (data.get("friendslist") or {}).get("friends", [])


# --------------------------------------------------------------------------- #
# Target parsing
# --------------------------------------------------------------------------- #

_ID64 = re.compile(r"^7656119\d{10}$")
_STEAM2 = re.compile(r"^STEAM_[0-5]:([01]):(\d+)$", re.I)
_STEAM3 = re.compile(r"^\[?U:1:(\d+)\]?$", re.I)
_VANITY = re.compile(r"^[A-Za-z0-9_-]{2,32}$")


def parse_target(raw: str) -> Tuple[str, str]:
    """Return ("id64", steamid64) or ("vanity", name)."""
    s = raw.strip()
    if "steamcommunity.com" in s.lower() or s.lower().startswith(("http://", "https://")):
        if not s.lower().startswith(("http://", "https://")):
            s = "https://" + s
        parts = [p for p in urlparse(s).path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "profiles":
            s = parts[1]
        elif len(parts) >= 2 and parts[0] == "id":
            return ("vanity", parts[1])
        else:
            raise ValueError(f"unrecognised profile URL: {raw}")
    if _ID64.match(s):
        return ("id64", s)
    m = _STEAM2.match(s)
    if m:
        return ("id64", str(STEAMID64_BASE + int(m.group(2)) * 2 + int(m.group(1))))
    m = _STEAM3.match(s)
    if m:
        return ("id64", str(STEAMID64_BASE + int(m.group(1))))
    if _VANITY.match(s):
        return ("vanity", s)
    raise ValueError(f"can't interpret target: {raw}")


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class Player:
    steamid: str
    degree: int                         # 0 = target, 1 = friend, 2 = friend of friend
    name: str = ""
    profile_url: str = ""
    visibility: str = "unknown"
    created: Optional[int] = None
    vac_banned: bool = False
    vac_bans: int = 0
    game_bans: int = 0
    economy_ban: str = "none"           # none / probation / banned
    community_banned: bool = False
    days_since_last_ban: Optional[int] = None
    friend_since: Optional[int] = None  # degree 1 only
    via: List[str] = field(default_factory=list)  # degree 2: which friends link them
    friends_list: str = "not checked"
    friend_count: Optional[int] = None
    error: Optional[str] = None
    matched: bool = False               # set by the ban-type filter after the scan
    via_names: List[str] = field(default_factory=list)  # names for `via`, set after the scan
    mutuals: List[str] = field(default_factory=list)    # degree 1: other direct friends in their list
    friends_raw: Optional[List[Tuple[str, Optional[int]]]] = None  # full fetched list (--db)

    def has(self, ban_type: str) -> bool:
        return BAN_TYPES[ban_type](self)

    @property
    def flagged(self) -> bool:
        """Has any ban of any type, regardless of filters."""
        return any(self.has(t) for t in BAN_TYPES)

    @property
    def last_ban_ts(self) -> Optional[int]:
        if self.days_since_last_ban is None:
            return None
        return int(time.time()) - self.days_since_last_ban * DAY

    @property
    def ban_after_friendship(self) -> Optional[bool]:
        """Was the most recent VAC/game ban issued after they became friends?
        Day-granular approximation; only meaningful for degree-1 friends."""
        if self.days_since_last_ban is None or not self.friend_since:
            return None
        friend_days = (time.time() - self.friend_since) / DAY
        return self.days_since_last_ban < friend_days

    def to_dict(self) -> dict:
        return {
            "steamid": self.steamid,
            "degree": self.degree,
            "name": self.name,
            "profile_url": self.profile_url or f"https://steamcommunity.com/profiles/{self.steamid}",
            "visibility": self.visibility,
            "created": iso(self.created),
            "matched": self.matched,
            "any_ban": self.flagged,
            "vac_banned": self.vac_banned,
            "vac_bans": self.vac_bans,
            "game_bans": self.game_bans,
            "economy_ban": self.economy_ban,
            "community_banned": self.community_banned,
            "days_since_last_ban": self.days_since_last_ban,
            "last_ban_date_approx": iso(self.last_ban_ts),
            "friend_since": iso(self.friend_since),
            "ban_after_friendship": self.ban_after_friendship,
            "via": self.via,
            "via_names": self.via_names,
            "friends_list": self.friends_list,
            "friend_count": self.friend_count,
            "error": self.error,
        }


BAN_TYPES = {
    "vac": lambda p: p.vac_banned or p.vac_bans > 0,
    "game": lambda p: p.game_bans > 0,
    "trade": lambda p: p.economy_ban not in ("none", ""),   # banned or probation
    "community": lambda p: p.community_banned,
}
BAN_LABELS = {"vac": "VAC", "game": "game", "trade": "trade", "community": "community"}


class BanFilter:
    def __init__(self, types: List[str], mode: str = "any"):
        self.types = types or list(BAN_TYPES)
        self.mode = mode
        self.default = not types and mode == "any"

    def __call__(self, p: Player) -> bool:
        hits = [p.has(t) for t in self.types]
        return all(hits) if self.mode == "all" else any(hits)

    def describe(self) -> str:
        names = [BAN_LABELS[t] for t in self.types]
        joiner = " and " if self.mode == "all" else " or "
        return joiner.join(names)


def iso(ts: Optional[int]) -> Optional[str]:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def apply_summary(p: Player, s: Optional[dict]) -> None:
    if not s:
        p.visibility = "missing"  # deleted / invalid account
        return
    p.name = s.get("personaname", "")
    p.profile_url = s.get("profileurl", "")
    p.visibility = "public" if s.get("communityvisibilitystate") == 3 else "private"
    if s.get("profilestate") != 1:
        p.visibility += " (not set up)"
    p.created = s.get("timecreated")


def apply_bans(p: Player, b: Optional[dict]) -> None:
    if not b:
        return
    p.vac_banned = bool(b.get("VACBanned"))
    p.vac_bans = int(b.get("NumberOfVACBans") or 0)
    p.game_bans = int(b.get("NumberOfGameBans") or 0)
    p.economy_ban = (b.get("EconomyBan") or "none").lower()
    p.community_banned = bool(b.get("CommunityBanned"))
    # DaysSinceLastBan is 0 when there are no VAC/game bans; only trust it if there are.
    if p.vac_banned or p.vac_bans or p.game_bans:
        p.days_since_last_ban = int(b.get("DaysSinceLastBan") or 0)


# --------------------------------------------------------------------------- #
# Scan
# --------------------------------------------------------------------------- #

def log(msg: str, quiet: bool) -> None:
    if not quiet:
        print(msg, file=sys.stderr, flush=True)


def scan(api: SteamAPI, target_id: str, depth: int, workers: int,
         quiet: bool) -> Dict[str, Player]:
    players: Dict[str, Player] = {target_id: Player(target_id, 0)}
    target = players[target_id]
    summaries: Dict[str, dict] = {}

    if depth >= 1:
        log(f"[{target_id}] fetching friends list", quiet)
        friends = api.friend_list(target_id)
        if friends is None:
            target.friends_list = "private"
        else:
            target.friends_list = "public"
            target.friend_count = len(friends)
            target.friends_raw = [(f["steamid"], f.get("friend_since")) for f in friends]
            for f in friends:
                sid = f["steamid"]
                if sid not in players:
                    players[sid] = Player(sid, 1, friend_since=f.get("friend_since"))

    if depth >= 2:
        deg1 = [sid for sid, p in players.items() if p.degree == 1]
        if deg1:
            log(f"[{target_id}] fetching summaries for {len(deg1)} friends", quiet)
            summaries.update(api.player_summaries(deg1))
            public = [sid for sid in deg1
                      if summaries.get(sid, {}).get("communityvisibilitystate") == 3]
            for sid in deg1:
                if sid not in public:
                    players[sid].friends_list = "private"
            log(f"[{target_id}] fetching {len(public)} friends' friend lists "
                f"({workers} workers)", quiet)

            def fetch(sid: str):
                try:
                    return sid, api.friend_list(sid), None
                except SteamAPIError as e:
                    return sid, None, str(e)

            with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                for sid, fl, err in ex.map(fetch, public):
                    p = players[sid]
                    if err:
                        p.friends_list, p.error = "error", err
                        continue
                    if fl is None:
                        p.friends_list = "private"
                        continue
                    p.friends_list, p.friend_count = "public", len(fl)
                    p.friends_raw = [(f["steamid"], f.get("friend_since")) for f in fl]
                    for f in fl:
                        fid = f["steamid"]
                        existing = players.get(fid)
                        if existing is None:
                            players[fid] = Player(fid, 2, via=[sid])
                        elif existing.degree == 2:
                            existing.via.append(sid)
                        elif existing.degree == 1:
                            p.mutuals.append(fid)

    ids = list(players)
    missing = [sid for sid in ids if sid not in summaries]
    log(f"[{target_id}] fetching summaries and bans for {len(ids)} accounts", quiet)
    summaries.update(api.player_summaries(missing))
    bans = api.player_bans(ids)
    for sid, p in players.items():
        apply_summary(p, summaries.get(sid))
        apply_bans(p, bans.get(sid))
    return players


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #

class Style:
    def __init__(self, enabled: bool):
        self.on = enabled

    def _w(self, code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if self.on else s

    def red(self, s): return self._w("31;1", s)
    def yellow(self, s): return self._w("33", s)
    def magenta(self, s): return self._w("35", s)
    def green(self, s): return self._w("32", s)
    def dim(self, s): return self._w("2", s)
    def bold(self, s): return self._w("1", s)


def clean(s: str, width: int) -> str:
    s = "".join(ch for ch in s if ch.isprintable())
    return s if len(s) <= width else s[:width - 1] + "…"


def sort_key(p: Player):
    # Most recent VAC/game ban first, then trade/community-only, then clean.
    if p.days_since_last_ban is not None:
        return (0, p.days_since_last_ban)
    if p.flagged:
        return (1, 0)
    return (2, 0)


def ban_line(p: Player, st: Style) -> str:
    parts = []
    if p.vac_banned or p.vac_bans:
        parts.append(st.red(f"VAC x{p.vac_bans}"))
    if p.game_bans:
        parts.append(st.yellow(f"Game x{p.game_bans}"))
    if p.economy_ban not in ("none", ""):
        parts.append(st.magenta(f"Trade: {p.economy_ban}"))
    if p.community_banned:
        parts.append(st.magenta("Community banned"))
    if not parts:
        return st.green("no bans")
    if p.days_since_last_ban is not None:
        parts.append(f"last VAC/game ban {p.days_since_last_ban} days ago (~{iso(p.last_ban_ts)})")
    return ", ".join(parts)


def counts(ps: List[Player], bf: BanFilter) -> str:
    # Only break down the types the filter is looking at.
    return ", ".join(f"{BAN_LABELS[t]} {sum(1 for p in ps if p.has(t))}" for t in bf.types)


def match_line(label: str, ps: List[Player], bf: BanFilter) -> str:
    what = "with bans" if bf.default else f"matching {bf.describe()}"
    return f"  {label} {what}: {len(ps)} ({counts(ps, bf)})"


def via_text(p: Player, players: Dict[str, Player], width: int = 44) -> str:
    """'3: Alice, Bob +1' - how many of the target's friends link here, and who."""
    names = [clean(players[s].name or s, 18) for s in p.via]
    shown, text = [], ""
    for n in names:
        candidate = ", ".join(shown + [n])
        if shown and len(f"{len(names)}: {candidate} +{len(names)}") > width:
            break
        shown.append(n)
    text = f"{len(names)}: " + ", ".join(shown)
    if len(shown) < len(names):
        text += f" +{len(names) - len(shown)}"
    return text


def table(rows: List[Player], degree: int, st: Style, bf: BanFilter,
          players: Optional[Dict[str, Player]] = None) -> str:
    headers = ["SteamID64", "Name", "VAC", "Game", "Trade", "Comm", "Last ban"]
    headers += ["Friends since", "Ban after?"] if degree == 1 else ["Via (target's friends)"]
    data = []
    for p in rows:
        r = [p.steamid, clean(p.name or "?", 24),
             str(p.vac_bans) if (p.vac_banned or p.vac_bans) else "-",
             str(p.game_bans) if p.game_bans else "-",
             p.economy_ban if p.economy_ban not in ("none", "") else "-",
             "yes" if p.community_banned else "-",
             f"{p.days_since_last_ban}d" if p.days_since_last_ban is not None else "-"]
        if degree == 1:
            after = p.ban_after_friendship
            r += [iso(p.friend_since) or "-",
                  "-" if after is None else ("yes" if after else "no")]
        else:
            r += [via_text(p, players or {})]
        data.append(r)
    widths = [max(len(h), *(len(r[i]) for r in data)) for i, h in enumerate(headers)]
    out = ["  " + "  ".join(st.bold(h.ljust(w)) for h, w in zip(headers, widths))]
    for p, r in zip(rows, data):
        cells = [c.ljust(w) for c, w in zip(r, widths)]
        # Colour the ban types being filtered on; dim the others so the
        # selected columns stand out (other bans are still shown for context).
        for col, t, colour in ((2, "vac", st.red), (3, "game", st.yellow),
                               (4, "trade", st.magenta), (5, "community", st.magenta)):
            if p.has(t):
                cells[col] = colour(cells[col]) if t in bf.types else st.dim(cells[col])
        out.append("  " + "  ".join(cells))
    return "\n".join(out)


def by_friend_section(players: Dict[str, Player], hits: List[Player],
                      st: Style, bf: BanFilter) -> str:
    """Group matching friends-of-friends under the target's friend(s) that link them."""
    groups: Dict[str, List[Player]] = {}
    for p in hits:
        for src in p.via:
            groups.setdefault(src, []).append(p)
    what = "with bans" if bf.default else f"matching {bf.describe()}"
    out = [st.bold(f"Friends-of-friends {what}, by source friend:")]
    for src, fofs in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        f = players[src]
        own = "" if not f.flagged else "  [" + ban_line(f, st).split(", last")[0] + "]"
        total = f.friend_count or 0
        pct = (f" ({len(fofs) / total:.0%} of their {total} friend{'s' if total != 1 else ''})"
               if total else "")
        out.append(f"  {clean(f.name or '?', 30)} ({f.steamid}): "
                   f"{len(fofs)}{pct}{own}")
        for p in sorted(fofs, key=sort_key):
            out.append(f"      {p.steamid}  {clean(p.name or '?', 24):<24}  {ban_line(p, st)}")
    return "\n".join(out)


def report(players: Dict[str, Player], target_id: str, depth: int,
           show_all: bool, st: Style, bf: BanFilter, by_friend: bool = False) -> str:
    t = players[target_id]
    title_suffix = "" if show_all else (" with bans" if bf.default
                                        else f" matching {bf.describe()}")
    lines = [
        st.bold(f"Target: {clean(t.name or '?', 60)} ({t.steamid})"),
        f"  {t.profile_url or 'https://steamcommunity.com/profiles/' + t.steamid}",
        f"  Profile: {t.visibility}" + (f" | created {iso(t.created)}" if t.created else ""),
        f"  Bans: {ban_line(t, st)}",
    ]
    if not bf.default:
        lines.append(f"  Filter: {bf.describe()} -> target "
                     + ("MATCHES" if t.matched else "does not match"))
    if depth >= 1:
        if t.friends_list != "public":
            lines.append(f"  Friends list: {t.friends_list} - can't enumerate friends")
        else:
            deg1 = [p for p in players.values() if p.degree == 1]
            hits = [p for p in deg1 if p.matched]
            after = sum(1 for p in hits if p.ban_after_friendship)
            lines.append(f"  Friends list: public, {len(deg1)} friends")
            lines.append(match_line("Friends", hits, bf)
                         + (f"; {after} banned after becoming friends" if after else ""))
            rows = sorted(deg1 if show_all else hits, key=sort_key)
            if rows:
                lines += ["", st.bold("Friends" + title_suffix + ":"),
                          table(rows, 1, st, bf)]
    if depth >= 2 and t.friends_list == "public":
        deg1 = [p for p in players.values() if p.degree == 1]
        deg2 = [p for p in players.values() if p.degree == 2]
        priv = sum(1 for p in deg1 if p.friends_list == "private")
        errs = sum(1 for p in deg1 if p.friends_list == "error")
        hits = [p for p in deg2 if p.matched]
        lines += ["", f"  Friends-of-friends: {len(deg2)} unique accounts "
                      f"(from {len(deg1) - priv - errs} public friend lists; "
                      f"{priv} private" + (f", {errs} errors" if errs else "") + ")",
                  match_line("Friends-of-friends", hits, bf)]
        rows = sorted(deg2 if show_all else hits, key=sort_key)
        if rows:
            lines += ["", st.bold("Friends-of-friends" + title_suffix + ":"),
                      table(rows, 2, st, bf, players)]
        if by_friend and hits:
            lines += ["", by_friend_section(players, hits, st, bf)]
    return "\n".join(lines)


def export_rows(results: List[Tuple[str, Dict[str, Player]]], show_all: bool):
    for target_id, players in results:
        for p in sorted(players.values(), key=lambda p: (p.degree, sort_key(p))):
            if p.degree == 0 or show_all or p.matched:
                yield target_id, p


def write_out(path: str, text: str) -> None:
    if path == "-":
        sys.stdout.write(text)
    else:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)


def to_json(results, show_all: bool, bf: BanFilter) -> str:
    out = []
    for target_id, players in results:
        t = players[target_id]
        rest = [p for p in players.values() if p.degree > 0]
        out.append({
            "filter": {"types": bf.types, "match": bf.mode},
            "target": t.to_dict(),
            "summary": {
                "friends": sum(1 for p in rest if p.degree == 1),
                "friends_matched": sum(1 for p in rest if p.degree == 1 and p.matched),
                "friends_of_friends": sum(1 for p in rest if p.degree == 2),
                "friends_of_friends_matched": sum(1 for p in rest if p.degree == 2 and p.matched),
            },
            "players": [p.to_dict() for _, p in export_rows([(target_id, players)], show_all)
                        if p.degree > 0],
        })
    return json.dumps(out, indent=2, ensure_ascii=False) + "\n"


def to_csv(results, show_all: bool) -> str:
    buf = io.StringIO()
    fields = ["target_steamid"] + list(Player("0", 0).to_dict().keys())
    w = csv.DictWriter(buf, fieldnames=fields)
    w.writeheader()
    for target_id, p in export_rows(results, show_all):
        d = p.to_dict()
        d["via"] = ";".join(d["via"])
        d["via_names"] = ";".join(d["via_names"])
        w.writerow({"target_steamid": target_id, **d})
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# HTML reports (D3 network graph) and results index
# --------------------------------------------------------------------------- #

D3_CDN = "https://cdn.jsdelivr.net/npm/d3@7.9.2/dist/d3.min.js"
D3_CDN_SRI = "sha384-LxfWGZyh6PaLjBRPf7NWiEYs9Mn0UQ6ZmqbLLZhxlOBBNWF2a2K0Pfc5efkrNnhQ"
HTML_FORMAT = 1


def short_bans(p: Player) -> str:
    parts = []
    if p.has("vac"):
        parts.append(f"VAC x{max(p.vac_bans, 1)}")
    if p.game_bans:
        parts.append(f"Game x{p.game_bans}")
    if p.has("trade"):
        parts.append(f"Trade {p.economy_ban}")
    if p.community_banned:
        parts.append("Community")
    return ", ".join(parts) or "none"


BAN_BITS = {"vac": 1, "game": 2, "trade": 4, "community": 8}


def ban_mask(p: Player) -> int:
    return sum(bit for t, bit in BAN_BITS.items() if p.has(t))


def friend_stats(masks: Iterable[int], total: int) -> dict:
    """Friends-list breakdown for the page: total friends, and how many have each
    combination of ban types (bitmask -> count). Keeping the combinations lets the
    page compute the share for whichever ban types are ticked without
    double-counting accounts that have more than one."""
    hist: Dict[str, int] = {}
    for m in masks:
        if m:
            hist[str(m)] = hist.get(str(m), 0) + 1
    return {"total": total, "masks": hist}


def graph_node(p: Player) -> dict:
    return {
        "id": p.steamid,
        "name": p.name,
        "degree": p.degree,
        "matched": p.matched,
        "any_ban": p.flagged,
        "vac": max(p.vac_bans, 1) if p.has("vac") else 0,
        "game": p.game_bans,
        "trade": p.economy_ban if p.has("trade") else None,
        "community": p.community_banned,
        "days": p.days_since_last_ban,
        "last_ban": iso(p.last_ban_ts),
        "friend_since": iso(p.friend_since),
        "ban_after": p.ban_after_friendship,
        "visibility": p.visibility,
        "created": iso(p.created),
        "friends_list": p.friends_list,
        "friend_count": p.friend_count,
    }


def graph_data(players: Dict[str, Player], target_id: str, depth: int,
               bf: BanFilter, show_all: bool) -> dict:
    """Nodes: target, every direct friend, and friends-of-friends that match the
    filter (all of them with --all). Links: target-friend, friend-friend
    (mutual) and friend-fof."""
    t = players[target_id]
    include = {sid: p for sid, p in players.items()
               if p.degree < 2 or p.matched or show_all}
    links, mutual_pairs = [], set()
    for sid, p in include.items():
        if p.degree == 1:
            links.append({"source": target_id, "target": sid, "kind": "friend"})
            for m in p.mutuals:
                if m in include:
                    mutual_pairs.add(tuple(sorted((sid, m))))
        elif p.degree == 2:
            for v in p.via:
                links.append({"source": v, "target": sid, "kind": "fof"})
    links += [{"source": a, "target": b, "kind": "mutual"} for a, b in sorted(mutual_pairs)]
    deg1 = [p for p in players.values() if p.degree == 1]
    deg2 = [p for p in players.values() if p.degree == 2]
    nodes = []
    for p in include.values():
        node = graph_node(p)
        if p.friends_raw is not None:
            node["friend_stats"] = friend_stats(
                (ban_mask(players[fid]) for fid, _ in p.friends_raw if fid in players),
                len(p.friends_raw))
        nodes.append(node)
    return {
        "format": HTML_FORMAT,
        "tool": f"steamban {__version__}",
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target_id": target_id,
        "target_name": t.name,
        "target_bans": short_bans(t),
        "target_matched": t.matched,
        "depth": depth,
        "filter": {"types": bf.types, "match": bf.mode, "default": bf.default,
                   "label": "all ban types" if bf.default else bf.describe()},
        "show_all": show_all,
        "summary": {
            "friends_list": t.friends_list,
            "friends": len(deg1),
            "friends_matched": sum(1 for p in deg1 if p.matched),
            "friends_public_lists": sum(1 for p in deg1 if p.friends_list == "public"),
            "fof_total": len(deg2),
            "fof_matched": sum(1 for p in deg2 if p.matched),
        },
        "nodes": nodes,
        "links": links,
    }


def _json_for_html(obj) -> str:
    # Safe to embed in <script type="application/json">: no '</script>' breakouts.
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def _stat(value, label: str) -> str:
    return (f'<div class="stat"><b>{html.escape(str(value))}</b>'
            f'<span>{html.escape(label)}</span></div>')


def _graph_page(title: str, header: str, data: dict, prefix: str,
                d3_src: str, d3_sri: Optional[str]) -> str:
    """Shared page shell: header HTML (already escaped) + graph, panel and table."""
    e = html.escape
    sri = f' integrity="{e(d3_sri)}" crossorigin="anonymous"' if d3_sri else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="generator" content="{e(data['tool'])}">
<title>{e(title)}</title>
<link rel="stylesheet" href="{prefix}assets/steamban.css">
</head>
<body>
<header class="top">
{header}
</header>
<main class="layout">
  <section class="graph-wrap" id="graph-wrap">
    <div class="controls">
      <span class="group" title="Ban types to highlight">
        <label><input type="checkbox" id="type-vac"> <i class="dot vac"></i>VAC</label>
        <label><input type="checkbox" id="type-game"> <i class="dot game"></i>Game</label>
        <label><input type="checkbox" id="type-trade"> <i class="dot trade"></i>Trade</label>
        <label><input type="checkbox" id="type-community"> <i class="dot community"></i>Community</label>
      </span>
      <span class="group">
        <label title="Show accounts without a highlighted ban"><input type="checkbox" id="show-clean" checked> Unflagged</label>
        <label><input type="checkbox" id="show-fof" checked> Friends-of-friends</label>
        <label title="Links between the target's own friends"><input type="checkbox" id="show-mutual" checked> Mutual links</label>
      </span>
      <span class="group">
        <input type="search" id="search" placeholder="Find name or SteamID64, Enter">
        <button type="button" id="fit">Fit</button>
        <button type="button" id="pause">Pause layout</button>
      </span>
    </div>
    <canvas id="graph" aria-label="Friend network graph"></canvas>
    <div id="tooltip" class="tooltip" hidden></div>
    <div class="legend">
      <span><i class="dot target"></i>{'Scanned account' if data.get('network') else 'Target'}</span>
      <span><i class="dot vac"></i>VAC</span>
      <span><i class="dot game"></i>Game</span>
      <span><i class="dot trade"></i>Trade</span>
      <span><i class="dot community"></i>Community</span>
      <span><i class="dot otherban"></i>Other ban</span>
      <span><i class="dot clean"></i>No ban</span>
      <span><i class="dot ring"></i>Banned after friending</span>
      <span>% = share of their friends flagged (zoom in)</span>
      <span class="muted">Large = {'scanned account' if data.get('network') else 'target'}, medium = friend, small = friend-of-friend</span>
    </div>
  </section>
  <aside id="panel" class="panel"></aside>
</main>
<section class="table-wrap">
  <h2 id="table-title">Matching accounts</h2>
  <table id="accounts"><thead></thead><tbody></tbody></table>
</section>
<script type="application/json" id="steamban-data">{_json_for_html(data)}</script>
<script src="{e(d3_src)}"{sri}></script>
<script src="{prefix}assets/steamban-graph.js"></script>
</body>
</html>
"""



def render_report(data: dict, d3_src: str, d3_sri: Optional[str]) -> str:
    e = html.escape
    s = data["summary"]
    name = data["target_name"] or "(no name)"
    sid = data["target_id"]
    stats = [_stat(data["target_bans"], "target bans")]
    if data["depth"] >= 1:
        if s["friends_list"] == "public":
            stats += [_stat(s["friends"], "friends"),
                      _stat(s["friends_matched"], "matching friends")]
        else:
            stats.append(_stat(s["friends_list"], "friends list"))
    if data["depth"] >= 2 and s["friends_list"] == "public":
        stats += [_stat(s["fof_matched"], f"matching of {s['fof_total']} friends-of-friends"),
                  _stat(s["friends_public_lists"], "public friend lists")]
    match_all = data["filter"]["match"] == "all" and len(data["filter"]["types"]) > 1
    header = f"""  <a class="back" href="../index.html">&larr; All results</a>
  <h1>{e(name)} <span class="sid">{e(sid)}</span></h1>
  <p class="meta">
    <a href="https://steamcommunity.com/profiles/{e(sid)}" target="_blank" rel="noopener noreferrer">Steam profile &#8599;</a>
    &middot; scanned {e(data['generated'].replace('T', ' ').replace('Z', ' UTC'))}
    &middot; depth {data['depth']}
    &middot; filter: {e(data['filter']['label'])}{' (match all)' if match_all else ''}
    &middot; <a href="../data/{e(data['_basename'])}.json">JSON</a>
  </p>
  <div class="stats">{''.join(stats)}</div>"""
    return _graph_page(f"steamban: {name} ({sid})", header, data, "../", d3_src, d3_sri)


def render_network(data: dict, d3_src: str, d3_sri: Optional[str]) -> str:
    e = html.escape
    s = data["summary"]
    by_id = {n["id"]: n for n in data["nodes"]}
    hub_links = []
    for sid in data["hubs"]:
        n = by_id.get(sid, {})
        label = f"{n.get('name') or '(no name)'} ({sid})"
        if n.get("report"):
            hub_links.append(f'<a href="reports/{e(n["report"])}.html">{e(label)}</a>')
        else:
            hub_links.append(e(label))
    stats = [
        _stat(s["hubs"], "scanned accounts"),
        _stat(s["friends"], "friends of scanned accounts"),
        _stat(s["friends_matched"], "banned friends"),
        _stat(s["outer_matched"], "banned friends-of-friends"),
        _stat(f"{s['accounts']:,}", "accounts in database"),
        _stat(f"{s['friendships']:,}", "friendships in database"),
    ]
    header = f"""  <a class="back" href="index.html">&larr; All results</a>
  <h1>Merged network</h1>
  <p class="meta">Every scan in the database combined &middot; built {e(data['generated'].replace('T', ' ').replace('Z', ' UTC'))}
    &middot; scanned accounts: {' &middot; '.join(hub_links) or 'none'}</p>
  <div class="stats">{''.join(stats)}</div>"""
    return _graph_page("steamban: merged network", header, data, "", d3_src, d3_sri)


def write_network(outdir: str, data: dict, d3_src: str, d3_sri: Optional[str]) -> str:
    path = os.path.join(outdir, "network.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(render_network(data, d3_src, d3_sri))
    return path


def write_assets(outdir: str) -> None:
    adir = os.path.join(outdir, "assets")
    os.makedirs(adir, exist_ok=True)
    for name, content in (("steamban.css", ASSET_CSS),
                          ("steamban-graph.js", ASSET_GRAPH_JS),
                          ("steamban-index.js", ASSET_INDEX_JS)):
        with open(os.path.join(adir, name), "w", encoding="utf-8") as fh:
            fh.write(content)


def write_html_report(outdir: str, data: dict, d3_src: str, d3_sri: Optional[str]) -> str:
    for sub in ("reports", "data"):
        os.makedirs(os.path.join(outdir, sub), exist_ok=True)
    stamp = data["generated"].replace("-", "").replace(":", "")  # 20261219T153400Z
    base = f"{data['target_id']}-{stamp}"
    n = 1
    while os.path.exists(os.path.join(outdir, "data", base + ".json")):
        n += 1
        base = f"{data['target_id']}-{stamp}-{n}"
    data["_basename"] = base
    with open(os.path.join(outdir, "data", base + ".json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
    path = os.path.join(outdir, "reports", base + ".html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(render_report(data, d3_src, d3_sri))
    return path


def rebuild_index(outdir: str) -> str:
    """Regenerate index.html from every stored data/*.json (newest first)."""
    e = html.escape
    ddir = os.path.join(outdir, "data")
    entries = []
    for fn in os.listdir(ddir) if os.path.isdir(ddir) else []:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(ddir, fn), encoding="utf-8") as fh:
                d = json.load(fh)
            d["_basename"] = fn[:-5]
            if os.path.exists(os.path.join(outdir, "reports", d["_basename"] + ".html")):
                entries.append(d)
        except (OSError, ValueError, KeyError):
            continue
    entries.sort(key=lambda d: (d.get("generated", ""), d["_basename"]), reverse=True)
    rows = []
    for d in entries:
        s = d.get("summary", {})
        sid = d.get("target_id", "?")
        name = d.get("target_name") or "(no name)"
        href = f"reports/{d['_basename']}.html"
        depth = d.get("depth", 0)
        friends = (f"{s.get('friends_matched', 0)} / {s.get('friends', 0)}"
                   if depth >= 1 and s.get("friends_list") == "public"
                   else (s.get("friends_list", "-") if depth >= 1 else "-"))
        fof = (f"{s.get('fof_matched', 0)} / {s.get('fof_total', 0)}"
               if depth >= 2 and s.get("friends_list") == "public" else "-")
        rows.append(
            f'<tr data-search="{e((sid + " " + name).lower())}">'
            f'<td class="mono">{e(d.get("generated", "").replace("T", " ").replace("Z", ""))}</td>'
            f'<td class="mono"><a href="{e(href)}">{e(sid)}</a></td>'
            f'<td><a href="{e(href)}">{e(name)}</a></td>'
            f'<td>{e(d.get("target_bans", "-"))}</td>'
            f'<td>{depth}</td>'
            f'<td>{e(d.get("filter", {}).get("label", "-"))}</td>'
            f'<td>{e(str(friends))}</td>'
            f'<td>{e(fof)}</td>'
            f'<td><a href="data/{e(d["_basename"])}.json">json</a></td></tr>')
    body = "\n".join(rows) or '<tr><td colspan="9" class="muted">No results stored yet.</td></tr>'
    network_link = ('  <p><a href="network.html">Merged network view</a> '
                    '<span class="muted">(every scan in the database combined)</span></p>'
                    if os.path.exists(os.path.join(outdir, "network.html")) else "")
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>steamban results</title>
<link rel="stylesheet" href="assets/steamban.css">
</head>
<body class="index">
<header class="top">
  <h1>steamban results</h1>
  <p class="meta">{len(entries)} stored scan{'s' if len(entries) != 1 else ''}, newest first. Updated {e(datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'))}.</p>
{network_link}
  <input type="search" id="filter" placeholder="Filter by name or SteamID64">
</header>
<section class="table-wrap">
<table id="results">
<thead><tr><th>Scanned (UTC)</th><th>SteamID64</th><th>Display name</th><th>Target bans</th>
<th>Depth</th><th>Filter</th><th>Matching friends</th><th>Matching friends-of-friends</th><th>Data</th></tr></thead>
<tbody>
{body}
</tbody>
</table>
</section>
<script src="assets/steamban-index.js"></script>
</body>
</html>
"""
    path = os.path.join(outdir, "index.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return path


ASSET_CSS = r"""
:root {
  --bg: #0e1116; --panel: #161b22; --border: #2a313c; --text: #d6dde6; --muted: #8b949e;
  --accent: #58a6ff; --target: #58a6ff; --vac: #f85149; --game: #f0a03e; --trade: #a371f7;
  --community: #db61a2; --otherban: #5c6670; --clean: #3a424d; --ring: #ffffff;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
.muted { color: var(--muted); }
.mono { font-family: ui-monospace, "Cascadia Mono", Consolas, monospace; }
.top { padding: 14px 24px 10px; border-bottom: 1px solid var(--border); }
.top h1 { margin: 4px 0; font-size: 22px; word-break: break-word; }
.back { font-size: 13px; }
.sid { color: var(--muted); font: 14px ui-monospace, Consolas, monospace; margin-left: 6px; }
.meta { color: var(--muted); margin: 4px 0 10px; }
.stats { display: flex; flex-wrap: wrap; gap: 8px 28px; }
.stat b { display: block; font-size: 18px; }
.stat span { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .04em; }
.layout { display: grid; grid-template-columns: 1fr 340px; height: calc(100vh - 150px); min-height: 520px; }
.graph-wrap { position: relative; overflow: hidden; border-right: 1px solid var(--border); }
#graph { display: block; width: 100%; height: 100%; cursor: grab; }
#graph:active { cursor: grabbing; }
.controls { position: absolute; top: 10px; left: 10px; right: 10px; z-index: 2;
  display: flex; flex-wrap: wrap; gap: 6px 18px; align-items: center;
  background: rgba(22, 27, 34, .88); border: 1px solid var(--border); border-radius: 6px; padding: 6px 10px; }
.controls .group { display: inline-flex; flex-wrap: wrap; gap: 4px 12px; align-items: center; }
.controls label { white-space: nowrap; cursor: pointer; user-select: none; }
input[type=search] { background: var(--bg); color: var(--text); border: 1px solid var(--border);
  border-radius: 4px; padding: 4px 8px; width: 240px; font: inherit; }
button { background: #21262d; color: var(--text); border: 1px solid var(--border); border-radius: 4px;
  padding: 3px 10px; font: inherit; cursor: pointer; }
button:hover { border-color: var(--muted); }
.legend { position: absolute; left: 10px; bottom: 10px; right: 10px; z-index: 2; display: flex; flex-wrap: wrap;
  gap: 4px 14px; font-size: 12px; background: rgba(22, 27, 34, .8); border: 1px solid var(--border);
  border-radius: 6px; padding: 5px 10px; pointer-events: none; }
.dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 5px; vertical-align: -1px; }
.dot.target { background: var(--target); } .dot.vac { background: var(--vac); }
.dot.game { background: var(--game); } .dot.trade { background: var(--trade); }
.dot.community { background: var(--community); } .dot.otherban { background: var(--otherban); }
.dot.clean { background: var(--clean); } .dot.ring { border: 2px solid var(--ring); }
.tooltip { position: absolute; z-index: 3; pointer-events: none; max-width: 300px; font-size: 12px;
  background: rgba(0, 0, 0, .88); border: 1px solid var(--border); border-radius: 4px; padding: 6px 8px; }
.tooltip b { display: block; word-break: break-word; }
.panel { background: var(--panel); padding: 14px 16px; overflow: auto; }
.panel h2 { margin: 0 0 2px; font-size: 17px; word-break: break-word; }
.panel h3 { margin: 16px 0 4px; font-size: 13px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
.panel dl { display: grid; grid-template-columns: minmax(6em, 42%) 1fr; gap: 3px 12px; margin: 12px 0; }
.panel dt { color: var(--muted); }
.panel dd { margin: 0; }
.panel ul { list-style: none; padding: 0; margin: 0; }
.panel li { margin: 1px 0; }
.linkish { background: none; border: 0; padding: 0; color: var(--accent); cursor: pointer; text-align: left; font: inherit; }
.linkish:hover { text-decoration: underline; }
.badge { display: inline-block; padding: 0 7px; border-radius: 3px; font-size: 12px; margin: 6px 4px 0 0; color: #0e1116; font-weight: 600; }
.badge.vac { background: var(--vac); } .badge.game { background: var(--game); }
.badge.trade { background: var(--trade); } .badge.community { background: var(--community); }
.badge.none { background: var(--clean); color: var(--text); }
.table-wrap { padding: 16px 24px 40px; overflow-x: auto; }
.table-wrap h2 { font-size: 16px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { text-align: left; padding: 4px 10px; border-bottom: 1px solid var(--border); white-space: nowrap; }
th { color: var(--muted); font-weight: 600; background: var(--bg); position: sticky; top: 0; }
#accounts th { cursor: pointer; user-select: none; }
#accounts tbody tr { cursor: pointer; }
tbody tr:hover { background: #1c2230; }
tr.selected { background: #22304a !important; }
td.c-vac { color: var(--vac); } td.c-game { color: var(--game); }
td.c-trade { color: var(--trade); } td.c-community { color: var(--community); }
.index .top input { margin-top: 6px; }
@media (max-width: 960px) {
  .layout { grid-template-columns: 1fr; height: auto; }
  .graph-wrap { height: 75vh; border-right: 0; }
}
"""

ASSET_INDEX_JS = r"""
(() => {
  "use strict";
  const box = document.getElementById("filter");
  const rows = Array.from(document.querySelectorAll("#results tbody tr[data-search]"));
  box.addEventListener("input", () => {
    const q = box.value.trim().toLowerCase();
    for (const r of rows) r.hidden = q !== "" && !r.dataset.search.includes(q);
  });
})();
"""

ASSET_GRAPH_JS = r"""
(() => {
  "use strict";
  // All Steam-supplied text (display names) is inserted with textContent only.
  const DATA = JSON.parse(document.getElementById("steamban-data").textContent);
  const TYPES = ["vac", "game", "trade", "community"];
  const HUB_IDS = DATA.hubs || [DATA.target_id];
  const MULTI = !!DATA.network;
  const REL = [MULTI ? "Scanned account" : "Target", "Friend", "Friend of friend"];
  const css = getComputedStyle(document.documentElement);
  const C = {};
  for (const k of [...TYPES, "target", "otherban", "clean", "ring", "accent", "muted"]) {
    C[k] = css.getPropertyValue("--" + k).trim() || "#888";
  }
  const HAS = {
    vac: n => n.vac > 0, game: n => n.game > 0,
    trade: n => !!n.trade, community: n => !!n.community,
  };

  // ---- data ---------------------------------------------------------------
  const nodes = DATA.nodes.map(n => Object.assign({}, n, {
    types: TYPES.filter(t => HAS[t](n)), via: [], fofs: [], mutuals: [], hubLinks: [],
  }));
  const byId = new Map(nodes.map(n => [n.id, n]));
  const links = DATA.links
    .filter(l => byId.has(l.source) && byId.has(l.target))
    .map(l => ({ source: byId.get(l.source), target: byId.get(l.target), kind: l.kind,
                 since: l.friend_since || null }));
  const adj = new Map(nodes.map(n => [n, new Set()]));
  for (const l of links) {
    adj.get(l.source).add(l.target);
    adj.get(l.target).add(l.source);
    if (l.kind === "fof") { l.target.via.push(l.source); l.source.fofs.push(l.target); }
    if (l.kind === "mutual") { l.source.mutuals.push(l.target); l.target.mutuals.push(l.source); }
    if (l.kind === "friend") {
      const [h, f] = l.source.degree === 0 ? [l.source, l.target] : [l.target, l.source];
      if (f.degree !== 0) f.hubLinks.push({ hub: h, since: l.since });
    }
  }
  const hubs = HUB_IDS.map(id => byId.get(id)).filter(Boolean);
  // A single target is pinned at the centre; several hubs float and find their own places.
  const pinned = hubs.length === 1 ? hubs[0] : null;
  if (pinned) { pinned.fx = 0; pinned.fy = 0; }
  for (const n of nodes) {
    n.r = n.degree === 0 ? 11
      : n.degree === 1 ? 4 + Math.min(6, Math.sqrt(n.fofs.length))
      : 2.6 + Math.min(4, (n.via.length - 1) * 0.8);
  }

  // ---- state & controls ---------------------------------------------------
  const state = {
    active: new Set(DATA.filter.types && DATA.filter.types.length ? DATA.filter.types : TYPES),
    showClean: true, showFof: true, showMutual: true, selected: null, hover: null,
    sortKey: "days", sortDir: 1,
  };
  const $ = id => document.getElementById(id);
  const hit = n => n.types.some(t => state.active.has(t));
  const BIT = { vac: 1, game: 2, trade: 4, community: 8 };
  // Share of a node's friends with any of the ticked ban types (only for accounts
  // whose friends list was fetched). Recomputed whenever the checkboxes change.
  function updateShares() {
    let mask = 0;
    for (const t of state.active) mask |= BIT[t];
    for (const n of nodes) {
      const fs = n.friend_stats;
      if (!fs || !fs.total) { n.share = null; n.shareText = ""; continue; }
      let c = 0;
      for (const [m, count] of Object.entries(fs.masks)) if (Number(m) & mask) c += count;
      const pct = 100 * c / fs.total;
      n.share = { count: c, total: fs.total, pct };
      n.shareText = c === 0 ? "0%" : pct < 1 ? "<1%" : Math.round(pct) + "%";
    }
  }
  const shareLine = n => n.share
    ? `${n.share.count} of ${n.share.total} friends flagged (${n.shareText})` : null;
  for (const t of TYPES) {
    const cb = $("type-" + t);
    cb.checked = state.active.has(t);
    cb.addEventListener("change", () => {
      cb.checked ? state.active.add(t) : state.active.delete(t);
      refresh();
    });
  }
  for (const [id, key] of [["show-clean", "showClean"], ["show-fof", "showFof"], ["show-mutual", "showMutual"]]) {
    $(id).checked = state[key];
    $(id).addEventListener("change", e => { state[key] = e.target.checked; refresh(); });
  }
  if (DATA.depth < 2) {
    $("show-fof").parentElement.hidden = true;
    $("show-mutual").parentElement.hidden = true;
  }

  let order = [];
  function computeVisible() {
    for (const n of nodes) {
      if (n.degree === 2) n.visible = state.showFof && (state.showClean || hit(n));
    }
    for (const n of nodes) {
      if (n.degree === 1) n.visible = state.showClean || hit(n) || n.fofs.some(f => f.visible);
    }
    for (const n of nodes) if (n.degree === 0) n.visible = true;
    for (const l of links) {
      l.visible = l.source.visible && l.target.visible
        && ((l.kind !== "mutual" && l.kind !== "other") || state.showMutual);
    }
    // Draw unflagged first so flagged nodes sit on top; target last.
    order = nodes.filter(n => n.visible).sort((a, b) =>
      (a.degree === 0) - (b.degree === 0) || hit(a) - hit(b) || b.degree - a.degree);
  }

  // ---- simulation ---------------------------------------------------------
  const sim = d3.forceSimulation(nodes)
    .force("link", d3.forceLink(links)
      .distance(l => l.kind === "friend" ? 90 : l.kind === "fof" ? 26 : 60)
      .strength(l => l.kind === "mutual" ? 0.02 : l.kind === "friend" ? 0.2 : 0.5))
    .force("charge", d3.forceManyBody()
      .strength(n => n.degree === 0 ? -400 : n.degree === 1 ? -45 : -7).distanceMax(500))
    .force("collide", d3.forceCollide(n => n.r + 1))
    .force("center", pinned ? null : d3.forceCenter(0, 0))
    .on("tick", draw);
  let fitted = false;
  sim.on("end", () => { if (!fitted) { fitted = true; fit(); } });

  // ---- canvas, zoom, drag -------------------------------------------------
  const canvas = $("graph");
  const ctx = canvas.getContext("2d");
  const wrap = $("graph-wrap");
  const tooltip = $("tooltip");
  let width = 0, height = 0, dpr = 1, transform = d3.zoomIdentity;

  function resize() {
    const rect = canvas.getBoundingClientRect();
    dpr = window.devicePixelRatio || 1;
    width = rect.width; height = rect.height;
    canvas.width = Math.max(1, Math.round(width * dpr));
    canvas.height = Math.max(1, Math.round(height * dpr));
    draw();
  }

  function nodeAt(mx, my, slackPx = 6) {
    const [x, y] = transform.invert([mx, my]);
    const lim = slackPx / transform.k;
    let best = null, bestD = Infinity;
    for (const n of order) {
      const d = Math.hypot(n.x - x, n.y - y) - n.r;
      if (d < lim && d <= bestD) { best = n; bestD = d; }
    }
    return best;
  }

  const zoom = d3.zoom().scaleExtent([0.03, 10])
    .on("zoom", e => { transform = e.transform; draw(); });
  const drag = d3.drag()
    .subject(e => {
      const n = nodeAt(e.x, e.y);
      return n ? { n, x: transform.applyX(n.x), y: transform.applyY(n.y) } : null;
    })
    .on("start", e => {
      if (!e.active && !paused) sim.alphaTarget(0.15).restart();
      e.subject.n.fx = e.subject.n.x; e.subject.n.fy = e.subject.n.y;
    })
    .on("drag", e => {
      e.subject.n.fx = transform.invertX(e.x); e.subject.n.fy = transform.invertY(e.y);
      if (paused) { e.subject.n.x = e.subject.n.fx; e.subject.n.y = e.subject.n.fy; draw(); }
    })
    .on("end", e => {
      if (!e.active) sim.alphaTarget(0);
      if (e.subject.n !== pinned) { e.subject.n.fx = null; e.subject.n.fy = null; }
    });
  d3.select(canvas).call(drag).call(zoom).on("dblclick.zoom", null);

  canvas.addEventListener("mousemove", e => {
    const [mx, my] = d3.pointer(e, canvas);
    const n = nodeAt(mx, my);
    if (n !== state.hover) { state.hover = n; draw(); }
    if (!n) { tooltip.hidden = true; return; }
    tooltip.replaceChildren(...[
      el("b", { text: n.name || "(no name)" }),
      el("div", { class: "mono muted", text: n.id }),
      el("div", { text: `${REL[n.degree]} · ${banText(n)}` }),
      n.share ? el("div", { text: shareLine(n) }) : null,
      n.degree === 2 ? el("div", { class: "muted", text: `via ${n.via.map(v => v.name || v.id).join(", ")}` }) : null,
      MULTI && n.degree === 1 ? el("div", { class: "muted", text: `friend of ${n.hubLinks.map(x => x.hub.name || x.hub.id).join(", ")}` }) : null,
    ].filter(Boolean));  // replaceChildren() would print a literal "null" otherwise
    tooltip.hidden = false;
    const tw = tooltip.offsetWidth, th = tooltip.offsetHeight;
    tooltip.style.left = Math.min(mx + 14, width - tw - 6) + "px";
    tooltip.style.top = Math.min(my + 14, height - th - 6) + "px";
  });
  canvas.addEventListener("mouseleave", () => { tooltip.hidden = true; state.hover = null; draw(); });
  canvas.addEventListener("click", e => {
    const [mx, my] = d3.pointer(e, canvas);
    select(nodeAt(mx, my));
  });

  function fit() {
    const vis = order.length ? order : nodes;
    const xs = vis.map(n => n.x), ys = vis.map(n => n.y);
    const [x0, x1, y0, y1] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
    const k = Math.min(4, 0.9 * Math.min(width / Math.max(1, x1 - x0), (height - 90) / Math.max(1, y1 - y0)));
    const t = d3.zoomIdentity.translate(width / 2, height / 2 + 10).scale(k)
      .translate(-(x0 + x1) / 2, -(y0 + y1) / 2);
    d3.select(canvas).transition().duration(600).call(zoom.transform, t);
  }
  $("fit").addEventListener("click", fit);
  let paused = false;
  $("pause").addEventListener("click", e => {
    paused = !paused;
    paused ? sim.stop() : sim.alpha(0.3).restart();
    e.target.textContent = paused ? "Resume layout" : "Pause layout";
  });

  // ---- drawing ------------------------------------------------------------
  function colour(n) {
    if (n.degree === 0) return C.target;
    const t = TYPES.find(t => state.active.has(t) && n.types.includes(t));
    if (t) return C[t];
    return n.types.length ? C.otherban : C.clean;
  }
  let raf = 0;
  function draw() { if (!raf) raf = requestAnimationFrame(render); }
  function render() {
    raf = 0;
    const k = transform.k, sel = state.selected, nb = sel ? adj.get(sel) : null;
    const focus = n => !sel || n === sel || nb.has(n);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.translate(transform.x, transform.y);
    ctx.scale(k, k);

    // links, batched by style
    const batches = { friend: [], fof: [], mutual: [], other: [], lit: [] };
    for (const l of links) {
      if (!l.visible) continue;
      if (sel && (l.source === sel || l.target === sel)) batches.lit.push(l);
      else batches[l.kind].push(l);
    }
    const stroke = (arr, colourValue, alpha, w) => {
      if (!arr.length) return;
      ctx.globalAlpha = alpha; ctx.strokeStyle = colourValue; ctx.lineWidth = w / k;
      ctx.beginPath();
      for (const l of arr) { ctx.moveTo(l.source.x, l.source.y); ctx.lineTo(l.target.x, l.target.y); }
      ctx.stroke();
    };
    const dim = sel ? 0.25 : 1;
    stroke(batches.mutual, C.muted, 0.06 * dim, 1);
    stroke(batches.other, C.muted, 0.06 * dim, 1);
    stroke(batches.friend, C.muted, 0.22 * dim, 1);
    stroke(batches.fof, C.muted, 0.3 * dim, 1);
    stroke(batches.lit, C.ring, 0.8, 1.5);

    // nodes
    for (const n of order) {
      ctx.globalAlpha = focus(n) ? (hit(n) || n.degree === 0 ? 1 : 0.75) : 0.12;
      ctx.fillStyle = colour(n);
      ctx.beginPath(); ctx.arc(n.x, n.y, n.r, 0, 2 * Math.PI); ctx.fill();
      if (n.degree === 0 && n.types.length) {
        ctx.strokeStyle = C[n.types[0]]; ctx.lineWidth = 3; ctx.stroke();
      }
      if (n.ban_after && hit(n)) {
        ctx.strokeStyle = C.ring; ctx.lineWidth = Math.max(1, 1.5 / Math.sqrt(k)); ctx.stroke();
      }
      if (n === sel || n === state.hover) {
        ctx.globalAlpha = 1; ctx.strokeStyle = C.accent; ctx.lineWidth = 2.5 / k;
        ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 3 / k, 0, 2 * Math.PI); ctx.stroke();
      }
    }

    // Percentage of each node's friends that are flagged, drawn inside the node in
    // graph units so it scales with zoom. Hidden below ~7px on screen.
    ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.lineJoin = "round";
    for (const n of order) {
      if (!n.shareText) continue;
      const fsz = Math.min(n.r * 0.9, (2 * n.r * 0.86) / (0.58 * n.shareText.length));
      if (fsz * k < 7) continue;
      ctx.globalAlpha = focus(n) ? 1 : 0.15;
      ctx.font = `700 ${fsz}px system-ui, sans-serif`;
      ctx.lineWidth = fsz * 0.14; ctx.strokeStyle = "rgba(0,0,0,0.55)";
      ctx.strokeText(n.shareText, n.x, n.y + fsz * 0.04);
      ctx.fillStyle = "#ffffff";
      ctx.fillText(n.shareText, n.x, n.y + fsz * 0.04);
    }

    // labels: target always; selection and neighbours; flagged nodes when zoomed in
    ctx.globalAlpha = 1;
    ctx.font = `${12 / k}px system-ui, sans-serif`;
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    ctx.fillStyle = "#e6edf3";
    // Label a selection's neighbours only when there are few enough to read.
    let labelNb = null;
    if (sel) {
      const vis = [...nb].filter(m => m.visible);
      const flagged = vis.filter(hit);
      labelNb = new Set(vis.length <= 40 ? vis : flagged.length <= 40 ? flagged : []);
    }
    for (const n of order) {
      const show = n.degree === 0 || n === sel || (labelNb && labelNb.has(n)) || n === state.hover
        || (k > 2.2 && hit(n) && focus(n));
      if (show) ctx.fillText(n.name || n.id, n.x, n.y + n.r + 2 / k);
    }
  }

  // ---- helpers ------------------------------------------------------------
  function el(tag, props, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (k === "class") e.className = v;
      else if (k === "text") e.textContent = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v);
    }
    for (const c of kids) if (c != null) e.append(c);
    return e;
  }
  const profileUrl = id => "https://steamcommunity.com/profiles/" + encodeURIComponent(id);
  function banText(n) {
    const p = [];
    if (n.vac) p.push(`VAC x${n.vac}`);
    if (n.game) p.push(`Game x${n.game}`);
    if (n.trade) p.push(`Trade ${n.trade}`);
    if (n.community) p.push("Community");
    return p.length ? p.join(", ") : "no bans";
  }
  const yesNo = v => v == null ? "-" : (v ? "yes" : "no");

  // ---- selection & side panel ----------------------------------------------
  const panel = $("panel");
  function select(n, centre) {
    state.selected = n || null;
    renderPanel(state.selected);
    for (const tr of tbody.children) tr.classList.toggle("selected", tr._node === state.selected);
    if (n && centre) d3.select(canvas).transition().duration(600).call(zoom.translateTo, n.x, n.y);
    draw();
  }
  function nodeList(title, list, note) {
    if (!list.length) return [];
    const sorted = list.slice().sort((a, b) => hit(b) - hit(a) || (a.name || "").localeCompare(b.name || ""));
    const ul = el("ul");
    for (const m of sorted.slice(0, 100)) {
      const extra = note ? note(m) : (m.types.length ? banText(m) : "");
      ul.append(el("li", {},
        el("button", { class: "linkish", type: "button", text: m.name || m.id, onclick: () => select(m, true) }),
        extra ? el("span", { class: "muted", text: " · " + extra }) : null));
    }
    if (sorted.length > 100) ul.append(el("li", { class: "muted", text: `+${sorted.length - 100} more` }));
    return [el("h3", { text: `${title} (${list.length})` }), ul];
  }
  function renderPanel(n) {
    panel.replaceChildren();
    if (!n) {
      panel.append(
        el("h2", { text: "Details" }),
        el("p", { class: "muted", text: "Hover a node for a summary; click it for details and its connections. " +
          "Drag to move nodes, scroll to zoom, drag the background to pan." }),
        el("p", { class: "muted", text: `${nodes.length} nodes, ${links.length} links in this report.` }));
      return;
    }
    const badges = el("div");
    if (!n.types.length) badges.append(el("span", { class: "badge none", text: "no bans" }));
    for (const t of n.types) badges.append(el("span", { class: "badge " + t, text: banText({ [t]: n[t] }) }));
    const dl = el("dl");
    const row = (k, v) => { if (v != null && v !== "") dl.append(el("dt", { text: k }), el("dd", { text: String(v) })); };
    row("Relation", REL[n.degree]);
    if (n.share) row("Friends flagged", `${n.share.count} of ${n.share.total} (${n.shareText})`);
    row("Profile", n.visibility);
    row("Created", n.created);
    if (n.days != null) row("Last VAC/game ban", `${n.days} days ago (~${n.last_ban})`);
    if (n.degree === 1) {
      if (!MULTI || n.hubLinks.length <= 1) row("Friends since", n.friend_since || "-");
      row("Banned after friending", yesNo(n.ban_after));
    }
    if (n.degree === 0 && n.scanned_at) {
      row("Last scanned", n.scanned_at.replace("T", " ").replace("Z", " UTC"));
      row("Scan depth", n.scan_depth);
    }
    const hubFriends = n.degree === 0 ? [...adj.get(n)].filter(m => m.degree === 1) : [];
    if (n.degree === 0 && MULTI) {
      row("Friends in graph", hubFriends.length);
      row("Shared friends", hubFriends.filter(m => m.hubLinks.length > 1).length);
    }
    if (n.updated) row("Data from", n.updated);
    if (n.friends_list && n.friends_list !== "not checked")
      row("Friends list", n.friends_list + (n.friend_count != null ? ` (${n.friend_count})` : ""));
    panel.append(
      el("h2", { text: n.name || "(no name)" }),
      el("div", { class: "mono muted", text: n.id }),
      el("a", { href: profileUrl(n.id), target: "_blank", rel: "noopener noreferrer", text: "Open Steam profile ↗" }),
      n.report ? el("div", {}, el("a", { href: "reports/" + encodeURIComponent(n.report) + ".html", text: "Latest scan report" })) : null,
      badges, dl,
      ...(n.degree === 0 ? nodeList("Friends with highlighted bans", hubFriends.filter(hit)) : []),
      ...(MULTI && n.degree === 0 ? nodeList("Scanned accounts it is friends with",
            [...adj.get(n)].filter(m => m.degree === 0)) : []),
      ...(MULTI && n.degree === 1 ? nodeList("Friend of scanned accounts", n.hubLinks.map(x => x.hub),
            h => { const x = n.hubLinks.find(y => y.hub === h); return x && x.since ? "since " + x.since : ""; }) : []),
      ...(n.degree === 2 ? nodeList(MULTI ? "Linked via friends of scanned accounts" : "Linked via target's friends", n.via) : []),
      ...(n.degree === 1 ? nodeList(MULTI ? "Banned friends-of-friends linked" : "Friends-of-friends in this report", n.fofs) : []),
      ...(n.degree === 1 ? nodeList(MULTI ? "Also friends with" : "Mutual friends with target", n.mutuals) : []));
  }

  // ---- table ----------------------------------------------------------------
  const COLS = [
    { key: "id", label: "SteamID64", get: n => n.id, cls: "mono" },
    { key: "name", label: "Name", get: n => n.name || "(no name)", sort: n => (n.name || "").toLowerCase() },
    { key: "rel", label: "Relation", get: n => REL[n.degree], sort: n => n.degree },
    { key: "vac", label: "VAC", get: n => n.vac || "-", sort: n => -n.vac, cls: n => n.vac ? "c-vac" : "" },
    { key: "game", label: "Game", get: n => n.game || "-", sort: n => -n.game, cls: n => n.game ? "c-game" : "" },
    { key: "trade", label: "Trade", get: n => n.trade || "-", sort: n => n.trade ? 0 : 1, cls: n => n.trade ? "c-trade" : "" },
    { key: "community", label: "Comm", get: n => n.community ? "yes" : "-", sort: n => n.community ? 0 : 1, cls: n => n.community ? "c-community" : "" },
    { key: "days", label: "Last ban", get: n => n.days != null ? n.days + "d" : "-", sort: n => n.days != null ? n.days : 1e9 },
    { key: "since", label: "Friends since", get: n => n.friend_since || (n.hubLinks.length > 1 ? `${n.hubLinks.length} hubs` : "-"), sort: n => n.friend_since || "~" },
    { key: "after", label: "Ban after?", get: n => n.degree === 1 ? yesNo(n.ban_after) : "-", sort: n => n.ban_after ? 0 : n.ban_after === false ? 1 : 2 },
    { key: "share", label: "Friends flagged", get: n => n.share ? `${n.shareText} (${n.share.count}/${n.share.total})` : "-", sort: n => n.share ? -n.share.pct : 1 },
    { key: "links", label: "Links", get: n => n.degree === 2 ? `via ${n.via.length}` : n.degree === 1 ? `${n.fofs.length} fof` : "-", sort: n => -(n.via.length + n.fofs.length) },
  ];
  const thead = document.querySelector("#accounts thead");
  const tbody = document.querySelector("#accounts tbody");
  const headRow = el("tr");
  for (const c of COLS) {
    headRow.append(el("th", { text: c.label, onclick: () => {
      state.sortDir = state.sortKey === c.key ? -state.sortDir : 1;
      state.sortKey = c.key; buildTable();
    } }));
  }
  thead.append(headRow);
  function buildTable() {
    const col = COLS.find(c => c.key === state.sortKey);
    const key = col.sort || col.get;
    const rows = nodes.filter(hit).sort((a, b) => {
      const x = key(a), y = key(b);
      return (x < y ? -1 : x > y ? 1 : 0) * state.sortDir || a.degree - b.degree;
    });
    $("table-title").textContent = `Accounts with highlighted bans (${rows.length})`;
    tbody.replaceChildren(...rows.map(n => {
      const tr = el("tr", { onclick: () => {
        if (!n.visible) { state.showClean = true; state.showFof = true;
          $("show-clean").checked = true; $("show-fof").checked = true; refresh(); }
        select(n, true); window.scrollTo({ top: 0, behavior: "smooth" });
      } });
      tr._node = n;
      if (n === state.selected) tr.classList.add("selected");
      for (const c of COLS) {
        const cls = [typeof c.cls === "function" ? c.cls(n) : c.cls || ""].join(" ").trim();
        tr.append(el("td", cls ? { class: cls, text: String(c.get(n)) } : { text: String(c.get(n)) }));
      }
      return tr;
    }));
  }

  // ---- search ---------------------------------------------------------------
  $("search").addEventListener("keydown", e => {
    if (e.key !== "Enter") return;
    const q = e.target.value.trim().toLowerCase();
    if (!q) return;
    const n = byId.get(q) || nodes.find(n => n.id.includes(q))
      || nodes.find(n => (n.name || "").toLowerCase().includes(q));
    if (!n) { e.target.setCustomValidity("No match"); e.target.reportValidity(); return; }
    e.target.setCustomValidity("");
    if (!n.visible) {
      state.showClean = true; state.showFof = true;
      $("show-clean").checked = true; $("show-fof").checked = true; refresh();
    }
    select(n, true);
  });
  $("search").addEventListener("input", e => e.target.setCustomValidity(""));

  function refresh() { updateShares(); computeVisible(); buildTable(); renderPanel(state.selected); draw(); }

  // ---- go -------------------------------------------------------------------
  new ResizeObserver(resize).observe(canvas);
  resize();
  d3.select(canvas).call(zoom.transform, d3.zoomIdentity.translate(width / 2, height / 2 + 10).scale(0.6));
  refresh();
})();
"""


# --------------------------------------------------------------------------- #
# SQLite store (--db) and merged network graph
# --------------------------------------------------------------------------- #
# Latest state only: each account row holds its most recent profile and ban
# data, and friendships reflect the most recently fetched friend lists
# (a re-fetched public list replaces that account's previous friendships).

DB_SCHEMA_VERSION = 1
DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS scans (
  id           INTEGER PRIMARY KEY,
  target       TEXT NOT NULL,
  started_at   TEXT NOT NULL,
  depth        INTEGER NOT NULL,
  tool_version TEXT,
  report       TEXT                       -- basename of the HTML report, if any
);
CREATE INDEX IF NOT EXISTS scans_target ON scans (target);
CREATE TABLE IF NOT EXISTS accounts (
  steamid          TEXT PRIMARY KEY,
  name             TEXT,
  visibility       TEXT,
  created          TEXT,
  vac_bans         INTEGER NOT NULL DEFAULT 0,
  game_bans        INTEGER NOT NULL DEFAULT 0,
  economy_ban      TEXT    NOT NULL DEFAULT 'none',
  community_banned INTEGER NOT NULL DEFAULT 0,
  last_ban_date    TEXT,                  -- absolute date of most recent VAC/game ban
  friends_list     TEXT,                  -- public / private / error; NULL = never checked
  friend_count     INTEGER,
  updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS friendships (
  a            TEXT NOT NULL,
  b            TEXT NOT NULL,
  friend_since TEXT,
  last_seen    TEXT NOT NULL,
  PRIMARY KEY (a, b),
  CHECK (a < b)
);
CREATE INDEX IF NOT EXISTS friendships_b ON friendships (b);
"""


def db_open(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(os.path.expanduser(path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(DB_SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        with conn:
            conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                         (str(DB_SCHEMA_VERSION),))
    elif int(row[0]) > DB_SCHEMA_VERSION:
        raise SystemExit(f"error: {path} was written by a newer steamban "
                         f"(schema {row[0]}); upgrade the tool")
    return conn


def _pair(x: str, y: str) -> Tuple[str, str]:
    return (x, y) if x < y else (y, x)


def db_store_scan(conn: sqlite3.Connection, players: Dict[str, Player], target_id: str,
                  depth: int, started_at: str, report: Optional[str]) -> None:
    today = started_at[:10]
    with conn:  # one transaction per scan
        conn.execute("INSERT INTO scans (target, started_at, depth, tool_version, report) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (target_id, started_at, depth, __version__, report))
        conn.executemany("""
            INSERT INTO accounts (steamid, name, visibility, created, vac_bans, game_bans,
                                  economy_ban, community_banned, last_ban_date,
                                  friends_list, friend_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (steamid) DO UPDATE SET
              name = excluded.name, visibility = excluded.visibility,
              created = excluded.created, vac_bans = excluded.vac_bans,
              game_bans = excluded.game_bans, economy_ban = excluded.economy_ban,
              community_banned = excluded.community_banned,
              last_ban_date = excluded.last_ban_date,
              friends_list = COALESCE(excluded.friends_list, accounts.friends_list),
              friend_count = COALESCE(excluded.friend_count, accounts.friend_count),
              updated_at = excluded.updated_at
            """, [(
                p.steamid, p.name, p.visibility, iso(p.created),
                max(p.vac_bans, 1) if p.has("vac") else 0, p.game_bans,
                p.economy_ban or "none", int(p.community_banned), iso(p.last_ban_ts),
                None if p.friends_list == "not checked" else p.friends_list,
                p.friend_count, started_at,
            ) for p in players.values()])

        # Friendships: every fetched public list is authoritative for that account.
        for p in players.values():
            if p.friends_raw is None:
                continue
            new = {fid: iso(since) for fid, since in p.friends_raw}
            existing = {a if b == p.steamid else b for a, b in conn.execute(
                "SELECT a, b FROM friendships WHERE a = ? OR b = ?", (p.steamid, p.steamid))}
            gone = existing - set(new)
            conn.executemany("DELETE FROM friendships WHERE a = ? AND b = ?",
                             [_pair(p.steamid, g) for g in gone])
            conn.executemany("""
                INSERT INTO friendships (a, b, friend_since, last_seen) VALUES (?, ?, ?, ?)
                ON CONFLICT (a, b) DO UPDATE SET
                  friend_since = COALESCE(excluded.friend_since, friendships.friend_since),
                  last_seen = excluded.last_seen
                """, [(*_pair(p.steamid, fid), since, today) for fid, since in new.items()])


def db_stats(conn: sqlite3.Connection) -> dict:
    one = lambda q: conn.execute(q).fetchone()[0]
    return {
        "scans": one("SELECT COUNT(*) FROM scans"),
        "scanned_accounts": one("SELECT COUNT(DISTINCT target) FROM scans"),
        "accounts": one("SELECT COUNT(*) FROM accounts"),
        "friendships": one("SELECT COUNT(*) FROM friendships"),
    }


def network_data(conn: sqlite3.Connection, include_all: bool = False) -> dict:
    """Merge every stored scan into one graph.

    Nodes: every scanned account (hub), every friend of a hub, and every banned
    account that is friends with one of those (all of them with include_all).
    Links: every stored friendship between included nodes."""
    hubs_rows = conn.execute("""
        SELECT s.target, s.started_at, s.depth, s.report FROM scans s
        JOIN (SELECT target, MAX(id) AS id FROM scans GROUP BY target) latest
          ON latest.id = s.id
        ORDER BY s.started_at""").fetchall()
    hub_info = {r[0]: {"scanned_at": r[1], "scan_depth": r[2], "report": r[3]} for r in hubs_rows}
    hubs = set(hub_info)

    adj: Dict[str, Dict[str, Optional[str]]] = {}
    for a, b, since in conn.execute("SELECT a, b, friend_since FROM friendships"):
        adj.setdefault(a, {})[b] = since
        adj.setdefault(b, {})[a] = since

    masks: Dict[str, int] = {}
    for sid, vac, game, econ, comm in conn.execute(
            "SELECT steamid, vac_bans, game_bans, economy_ban, community_banned FROM accounts "
            "WHERE vac_bans > 0 OR game_bans > 0 OR economy_ban != 'none' OR community_banned = 1"):
        masks[sid] = ((BAN_BITS["vac"] if vac else 0) | (BAN_BITS["game"] if game else 0)
                      | (BAN_BITS["trade"] if econ and econ != "none" else 0)
                      | (BAN_BITS["community"] if comm else 0))
    flagged = set(masks)
    friends = {f for h in hubs for f in adj.get(h, {})} - hubs
    outer = set()
    for f in friends | hubs:
        for x in adj.get(f, {}):
            if x not in hubs and x not in friends and (include_all or x in flagged):
                outer.add(x)
    include = hubs | friends | outer
    degree = {sid: 0 if sid in hubs else 1 if sid in friends else 2 for sid in include}

    accounts = {}
    cols = ("steamid", "name", "visibility", "created", "vac_bans", "game_bans", "economy_ban",
            "community_banned", "last_ban_date", "friends_list", "friend_count", "updated_at")
    ids = list(include)
    for i in range(0, len(ids), 900):  # stay under SQLite's bound-parameter limit
        chunk = ids[i:i + 900]
        q = f"SELECT {', '.join(cols)} FROM accounts WHERE steamid IN ({','.join('?' * len(chunk))})"
        for row in conn.execute(q, chunk):
            accounts[row[0]] = dict(zip(cols, row))

    today = datetime.now(timezone.utc).date()
    nodes = []
    for sid in include:
        a = accounts.get(sid, {"name": "", "vac_bans": 0, "game_bans": 0,
                               "economy_ban": "none", "community_banned": 0})
        last_ban = a.get("last_ban_date")
        days = (today - datetime.strptime(last_ban, "%Y-%m-%d").date()).days if last_ban else None
        hub_links = [(h, adj[sid][h]) for h in adj.get(sid, {}) if h in hubs] if degree[sid] == 1 else []
        ban_after = None
        if last_ban and hub_links and any(since for _, since in hub_links):
            ban_after = any(since and last_ban > since for _, since in hub_links)
        trade = a.get("economy_ban") or "none"
        node = {
            "id": sid, "name": a.get("name") or "", "degree": degree[sid],
            "vac": a.get("vac_bans") or 0, "game": a.get("game_bans") or 0,
            "trade": None if trade == "none" else trade,
            "community": bool(a.get("community_banned")),
            "days": days, "last_ban": last_ban,
            "friend_since": hub_links[0][1] if len(hub_links) == 1 else None,
            "ban_after": ban_after,
            "visibility": a.get("visibility"), "created": a.get("created"),
            "friends_list": a.get("friends_list") or "not checked",
            "friend_count": a.get("friend_count"),
            "updated": (a.get("updated_at") or "")[:10] or None,
        }
        node["any_ban"] = node["matched"] = bool(node["vac"] or node["game"] or node["trade"]
                                                 or node["community"])
        if sid in hub_info:
            node.update(hub_info[sid])
        # Only for accounts whose own list was fetched; for the rest we only know
        # the friendships that other people's lists happened to reveal.
        if a.get("friends_list") == "public":
            nbrs = adj.get(sid, {})
            node["friend_stats"] = friend_stats((masks.get(x, 0) for x in nbrs), len(nbrs))
        nodes.append(node)

    links = []
    for a, nbrs in adj.items():
        if a not in include:
            continue
        for b, since in nbrs.items():
            if b not in include or not a < b:
                continue
            da, db_ = degree[a], degree[b]
            if 0 in (da, db_):
                kind = "friend"
                src, dst = (a, b) if da <= db_ else (b, a)
            elif da == 1 and db_ == 1:
                kind, src, dst = "mutual", a, b
            elif {da, db_} == {1, 2}:
                kind = "fof"
                src, dst = (a, b) if da == 1 else (b, a)
            else:
                kind, src, dst = "other", a, b
            links.append({"source": src, "target": dst, "kind": kind, "friend_since": since})

    return {
        "format": HTML_FORMAT,
        "tool": f"steamban {__version__}",
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "network": True,
        "hubs": [r[0] for r in hubs_rows],
        "target_id": None,
        "depth": 2,
        "filter": {"types": list(BAN_TYPES), "match": "any", "default": True,
                   "label": "all ban types"},
        "show_all": include_all,
        "summary": {
            "hubs": len(hubs), "friends": len(friends),
            "friends_matched": sum(1 for n in nodes if n["degree"] == 1 and n["any_ban"]),
            "outer_matched": sum(1 for n in nodes if n["degree"] == 2 and n["any_ban"]),
            **db_stats(conn),
        },
        "nodes": nodes,
        "links": links,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def load_key(args) -> str:
    key = args.key
    if not key and args.key_file:
        with open(os.path.expanduser(args.key_file), encoding="utf-8") as fh:
            key = fh.read().strip()
    key = key or os.environ.get("STEAM_API_KEY", "").strip()
    if not key:
        raise SystemExit("error: no API key - use --key-file, STEAM_API_KEY or --key "
                         "(get one at https://steamcommunity.com/dev/apikey)")
    if not re.fullmatch(r"[0-9A-Fa-f]{32}", key):
        print("warning: API key doesn't look like a 32-char hex Steam key", file=sys.stderr)
    return key


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Check Steam profiles and their friends for VAC, game, trade and community bans.",
        epilog="With no ban-type flags every type is checked. "
               "Exit status: 0 no matches, 1 matches found, 2 error.")
    ap.add_argument("targets", nargs="*",
                    help="SteamID64, STEAM_0:X:Y, [U:1:N], vanity name, or profile URL "
                         "(may be omitted with --db and --html to just rebuild the pages)")
    ap.add_argument("-d", "--depth", type=int, choices=(0, 1, 2), default=1,
                    help="0 = target only, 1 = + friends (default), 2 = + friends of friends")
    ap.add_argument("-a", "--all", action="store_true",
                    help="list/export every account, not just matching ones")
    ap.add_argument("-b", "--by-friend", action="store_true",
                    help="depth 2: group matching friends-of-friends under the "
                         "target's friend(s) that link them")
    fg = ap.add_argument_group("ban-type filters (combine freely; default: all types)")
    fg.add_argument("--vac", dest="types", action="append_const", const="vac",
                    help="VAC bans")
    fg.add_argument("--game", dest="types", action="append_const", const="game",
                    help="developer-issued game bans")
    fg.add_argument("--trade", dest="types", action="append_const", const="trade",
                    help="trade/economy bans (banned or probation)")
    fg.add_argument("--community", dest="types", action="append_const", const="community",
                    help="Steam Community bans")
    fg.add_argument("--match", choices=("any", "all"), default="any",
                    help="'any' (default): at least one selected type; "
                         "'all': every selected type")
    ap.add_argument("--json", metavar="FILE", help="write JSON results ('-' for stdout)")
    ap.add_argument("--csv", metavar="FILE", help="write CSV results ('-' for stdout)")
    ap.add_argument("--html", metavar="DIR",
                    help="store an interactive D3 network-graph report for each target in DIR "
                         "and rebuild DIR/index.html listing every stored scan")
    ap.add_argument("--d3-src", metavar="URL", default=D3_CDN,
                    help="where report pages load D3 from (default: jsDelivr, pinned with SRI); "
                         "e.g. a self-hosted copy for strict CSP or offline use")
    ap.add_argument("--db", metavar="FILE",
                    help="store results in a SQLite database; with --html, also build "
                         "DIR/network.html merging every scan in the database")
    ap.add_argument("--key-file", metavar="PATH", help="file containing the Steam Web API key")
    ap.add_argument("--key", help="Steam Web API key (prefer --key-file or STEAM_API_KEY)")
    ap.add_argument("--workers", type=int, default=4,
                    help="parallel friend-list fetches at depth 2 (default 4)")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI colour")
    ap.add_argument("-q", "--quiet", action="store_true", help="no progress output on stderr")
    ap.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)

    if args.json == "-" and args.csv == "-":
        ap.error("only one of --json/--csv can write to stdout")
    # Expand ~ ourselves: systemd ExecStart and some cron setups pass it through literally.
    for attr in ("html", "db", "key_file"):
        if getattr(args, attr):
            setattr(args, attr, os.path.expanduser(getattr(args, attr)))
    if not args.targets and not (args.db and args.html):
        ap.error("no targets given (targets can only be omitted with --db and --html, "
                 "to rebuild the pages from the database)")

    api = None
    if args.targets:
        try:
            api = SteamAPI(load_key(args))
        except OSError as e:
            print(f"error: can't read key file: {e}", file=sys.stderr)
            return 2

    if args.by_friend and args.depth < 2:
        print("note: --by-friend only applies at --depth 2", file=sys.stderr)
    bf = BanFilter(sorted(set(args.types or []), key=list(BAN_TYPES).index), args.match)
    st = Style(sys.stdout.isatty() and not args.no_color and "NO_COLOR" not in os.environ)
    print_report = "-" not in (args.json, args.csv)
    results: List[Tuple[str, Dict[str, Player]]] = []
    scan_times: List[str] = []
    failed = False

    for raw in args.targets:
        try:
            kind, value = parse_target(raw)
            if kind == "vanity":
                sid = api.resolve_vanity(value)
                if not sid:
                    print(f"error: no Steam account with custom URL '{value}'", file=sys.stderr)
                    failed = True
                    continue
                value = sid
            started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            players = scan(api, value, args.depth, args.workers, args.quiet)
            for p in players.values():
                p.matched = bf(p)
                p.via_names = [players[s].name for s in p.via]
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            failed = True
            continue
        except SteamAPIError as e:
            print(f"error: {raw}: {e}", file=sys.stderr)
            failed = True
            continue
        results.append((value, players))
        scan_times.append(started)
        if print_report:
            if len(results) > 1:
                print()
            print(report(players, value, args.depth, args.all, st, bf, args.by_friend))

    try:
        reports: List[Optional[str]] = [None] * len(results)
        d3_sri = D3_CDN_SRI if args.d3_src == D3_CDN else None
        if args.html:
            write_assets(args.html)
            for i, (target_id, players) in enumerate(results):
                data = graph_data(players, target_id, args.depth, bf, args.all)
                path = write_html_report(args.html, data, args.d3_src, d3_sri)
                reports[i] = data["_basename"]
                log(f"HTML report: {path}", args.quiet)
        if args.db:
            try:
                conn = db_open(args.db)
                for i, (target_id, players) in enumerate(results):
                    db_store_scan(conn, players, target_id, args.depth, scan_times[i], reports[i])
                st_ = db_stats(conn)
                log(f"Database:    {args.db} ({st_['scanned_accounts']} scanned accounts, "
                    f"{st_['accounts']:,} accounts, {st_['friendships']:,} friendships)", args.quiet)
                if args.html:
                    net_src = args.d3_src
                    if "://" not in net_src and not net_src.startswith("/"):
                        # --d3-src is relative to reports/; network.html sits one level up
                        net_src = posixpath.normpath(posixpath.join("reports", net_src))
                    path = write_network(args.html, network_data(conn), net_src, d3_sri)
                    log(f"Network:     {path}", args.quiet)
                conn.close()
            except sqlite3.Error as e:
                print(f"error: database: {e}", file=sys.stderr)
                return 2
        if args.html:
            log(f"HTML index:  {rebuild_index(args.html)}", args.quiet)
        if args.json:
            write_out(args.json, to_json(results, args.all, bf))
        if args.csv:
            write_out(args.csv, to_csv(results, args.all))
    except OSError as e:
        print(f"error: can't write output: {e}", file=sys.stderr)
        return 2

    if api:
        log(f"{api.calls} API calls made", args.quiet)
    if failed and not results:
        return 2
    return 1 if any(p.matched for _, ps in results for p in ps.values()) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
