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
import io
import json
import os
import re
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

__version__ = "1.2.0"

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
                    for f in fl:
                        fid = f["steamid"]
                        existing = players.get(fid)
                        if existing is None:
                            players[fid] = Player(fid, 2, via=[sid])
                        elif existing.degree == 2:
                            existing.via.append(sid)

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
    ap.add_argument("targets", nargs="+",
                    help="SteamID64, STEAM_0:X:Y, [U:1:N], vanity name, or profile URL")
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
        if print_report:
            if len(results) > 1:
                print()
            print(report(players, value, args.depth, args.all, st, bf, args.by_friend))

    try:
        if args.json:
            write_out(args.json, to_json(results, args.all, bf))
        if args.csv:
            write_out(args.csv, to_csv(results, args.all))
    except OSError as e:
        print(f"error: can't write output: {e}", file=sys.stderr)
        return 2

    log(f"{api.calls} API calls made", args.quiet)
    if failed and not results:
        return 2
    return 1 if any(p.matched for _, ps in results for p in ps.values()) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
