"""IPTV watch progress kept in step with Emby / Jellyfin / Plex, without Trakt.

Viewarr keeps each Dispatcharr user's watch progress for IPTV and addon films and episodes in their app data (key
``viewarr_vod_progress``: {"tmdb_movie_693134": {"pos": 2415, "dur": 9960, "status": "watching", "updated_at": s},
"tmdb_tv_94997_s02_e04": {"status": "watched", "updated_at": s}, …}). A user who switches on "Sync IPTV progress with my
Emby / Jellyfin" in Viewarr also leaves their server's address, user id and token in their own app data (key
``viewarr_watch_servers``: {"servers": [{"kind": "emby"|"jellyfin", "url", "user_id", "token", "name"}]}), readable only by
them and admins. Every few minutes, for each such user and server:

  * Emby / Jellyfin → Viewarr: films and episodes played or part played there (with a TMDB id) go into the Viewarr list
    when newer than what it has;
  * Viewarr → Emby / Jellyfin: what's newer in Viewarr is marked there (played, unplayed, or the resume point), found
    in the library by TMDB id (episodes by their show's TMDB id, season and number).

The newer change wins (5 s leeway between clocks), as Viewarr's own sync between TVs does.

Something un-marked on the server simply stops being listed there, which looks the same as never played. So what each
server listed last time is remembered (watch_seen.json in the data folder: keys and the server's item ids, nothing
secret); a title that was listed and now isn't is asked about directly, and when the server says it's unplayed the
Viewarr entry becomes unwatched too, rather than being marked watched there again.

Kept in bounds, since the addresses are whatever a user typed in: http and https only, an answer of at most MAX_READ,
USER_BUDGET_S for one user's whole sync (the rest waits for the next round), a server that doesn't answer left alone
for 5 min, 15 min, then an hour at a time, and a title that isn't in a library not looked up again for MISS_TTL.
"""

import calendar
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

PROGRESS_KEY = "viewarr_vod_progress"
SERVERS_KEY = "viewarr_watch_servers"
MAX_BYTES = 120_000           # Dispatcharr allows 128 KiB per stored value
LEEWAY = 5
INDEX_TTL = 3600
TICKS = 10_000_000

MAX_READ = 20_000_000         # the most one answer may be (a whole library's list is a few MB)
USER_BUDGET_S = 60            # one user's sync, all their servers together
BACKOFF_S = (300, 900, 3600)  # a server that didn't answer: left alone this long after the 1st, 2nd, later failures
MISS_TTL = 6 * 3600           # "not in this library": not looked up again for this long
MARK_RETRY_S = 3600           # a title the server refused to mark: not tried (or logged) again for this long
MAX_CHECKS = 50               # titles gone from a server's list asked about per server per round (the rest next round)
SEEN_FILE = "watch_seen.json"

_index = {}  # (url, user) → (at, {("movie", tmdb): item id}, {tmdb series: series item id})
_down = {}     # server id → {"fails": n, "until": s}: servers that didn't answer (see BACKOFF_S)
_missing = {}  # server id → {viewarr key: not looked up again until s}
_bad_told = set()  # server ids whose address was refused, said once
_deadline = None   # when the user being synced runs out of time (epoch s), set by sync_user
_seen = None       # {"<user id>": {server id: {"at": s, "keys": {viewarr key: item id}}}}, loaded from SEEN_FILE


class _OutOfTime(Exception):
    """This user's sync has used its time; whatever is left waits for the next round."""


def _sid(srv):
    """A short id for one user's account on one server (for the memories here and in SEEN_FILE; not reversible)."""
    key = "%s|%s|%s" % ((srv.get("url") or "").rstrip("/"), srv.get("user_id") or "", (srv.get("token") or "")[-6:])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def address_ok(url):
    """True for a plain http(s) address with a host: the only kind a watch server can have (never file:, ftp: …)."""
    try:
        parts = urllib.parse.urlsplit(url if isinstance(url, str) else "")
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def backoff_s(fails):
    """How long a server is left alone after its [fails]th failure in a row."""
    return BACKOFF_S[min(max(fails, 1), len(BACKOFF_S)) - 1]


def _left(timeout):
    """The timeout for the next request: [timeout], or less when the user's time is nearly up."""
    if _deadline is None:
        return timeout
    left = _deadline - time.time()
    if left <= 0:
        raise _OutOfTime()
    return max(1.0, min(timeout, left))


def _opener():
    """Opens http and https only, redirects included (urllib's own opener also follows a redirect to ftp:)."""
    o = urllib.request.OpenerDirector()
    for h in (urllib.request.ProxyHandler(), urllib.request.HTTPHandler(), urllib.request.HTTPSHandler(),
              urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPRedirectHandler(),
              urllib.request.HTTPErrorProcessor(), urllib.request.UnknownHandler()):
        o.add_handler(h)
    return o


def _fetch(req, timeout):
    """The answer's bytes: at most MAX_READ, and never past the user's time."""
    if not address_ok(req.full_url):
        raise ValueError("not an http(s) address")
    with _opener().open(req, timeout=_left(timeout)) as r:
        parts, size = [], 0
        while True:
            chunk = r.read(65536)
            if not chunk:
                return b"".join(parts)
            size += len(chunk)
            if size > MAX_READ:
                raise ValueError("answer over %d MB" % (MAX_READ // 1_000_000))
            parts.append(chunk)
            _left(timeout)


def _is_missing(sid, vkey, now):
    until = (_missing.get(sid) or {}).get(vkey)
    return bool(until and until > now)


def _note_missing(sid, vkey, now, ttl=MISS_TTL):
    m = _missing.setdefault(sid, {})
    if len(m) > 5000:  # (kept small: the ones whose time is up go first)
        for k in [k for k, until in m.items() if until <= now]:
            del m[k]
    m[vkey] = now + ttl


def _req(srv, method, path, body=None, timeout=20):
    url = srv["url"].rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"X-Emby-Token": srv["token"], "Accept": "application/json", "User-Agent": "Viewarr-Plugin/0.5 (+https://github.com/petebutty/viewarr-plugin)"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    raw = _fetch(req, timeout)
    return json.loads(raw.decode("utf-8")) if raw else None


def _items(srv, params):
    q = urllib.parse.urlencode(params)
    return (_req(srv, "GET", f"/Users/{srv['user_id']}/Items?{q}") or {}).get("Items") or []


def _tmdb(item):
    p = item.get("ProviderIds") or {}
    v = p.get("Tmdb") or p.get("tmdb") or p.get("TMDB")
    try:
        return int(v) if v else None
    except ValueError:
        return None


def _when(item):
    """The item's last played time (epoch s) from its UserData, or 0."""
    s = ((item.get("UserData") or {}).get("LastPlayedDate") or "")[:19]
    try:
        return int(calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%S"))) if s else 0
    except ValueError:
        return 0


def server_state(srv):
    """What's played / part played on the server: {viewarr key: (status, pos s, dur s, when s, item id, title)}."""
    fields = "ProviderIds,UserData,SeriesId,ParentIndexNumber,IndexNumber,SeriesName,RunTimeTicks"
    got = {}
    for flt in ("IsPlayed", "IsResumable"):
        got.update({i["Id"]: i for i in _items(srv, {"Recursive": "true", "IncludeItemTypes": "Movie,Episode",
                                                         "Filters": flt, "Fields": fields, "Limit": 5000})})
    series_ids = sorted({i.get("SeriesId") for i in got.values() if i.get("Type") == "Episode" and i.get("SeriesId")})
    series_tmdb = {}
    for n in range(0, len(series_ids), 100):
        for s in _items(srv, {"Ids": ",".join(series_ids[n:n + 100]), "Fields": "ProviderIds"}):
            series_tmdb[s["Id"]] = _tmdb(s)
    out = {}
    for i in got.values():
        ud = i.get("UserData") or {}
        dur = int((i.get("RunTimeTicks") or 0) / TICKS)
        pos = int((ud.get("PlaybackPositionTicks") or 0) / TICKS)
        status = "watched" if ud.get("Played") else ("watching" if pos > 0 else None)
        if not status:
            continue
        if i.get("Type") == "Movie":
            t = _tmdb(i)
            if t:
                out[f"tmdb_movie_{t}"] = (status, pos, dur, _when(i), i["Id"], i.get("Name") or "")
        else:
            t = series_tmdb.get(i.get("SeriesId"))
            s, e = i.get("ParentIndexNumber"), i.get("IndexNumber")
            if t and s is not None and e is not None:
                out[f"tmdb_tv_{t}_s{int(s):02d}_e{int(e):02d}"] = (
                    status, pos, dur, _when(i), i["Id"], "%s S%02dE%02d" % (i.get("SeriesName") or "", int(s), int(e)))
    return out


def _library_index(srv):
    """Every film and show in the library by TMDB id (kept an hour): to mark something not played there yet."""
    key = (srv["url"], srv["user_id"])
    hit = _index.get(key)
    if hit and time.time() - hit[0] < INDEX_TTL:
        return hit[1], hit[2]
    movies, shows = {}, {}
    for i in _items(srv, {"Recursive": "true", "IncludeItemTypes": "Movie,Series", "Fields": "ProviderIds", "Limit": 20000}):
        t = _tmdb(i)
        if t:
            (movies if i.get("Type") == "Movie" else shows)[t] = i["Id"]
    _index[key] = (time.time(), movies, shows)
    return movies, shows


def _find(srv, vkey):
    """A Viewarr key → the server's item id, or None (not in that library)."""
    movies, shows = _library_index(srv)
    parts = vkey.split("_")
    try:
        if vkey.startswith("tmdb_movie_"):
            return movies.get(int(parts[2]))
        if vkey.startswith("tmdb_tv_"):
            series = shows.get(int(parts[2]))
            if not series:
                return None
            season, ep = int(parts[3][1:]), int(parts[4][1:])
            q = urllib.parse.urlencode({"season": season, "userId": srv["user_id"]})
            for e in (_req(srv, "GET", f"/Shows/{series}/Episodes?{q}") or {}).get("Items") or []:
                if e.get("IndexNumber") == ep:
                    return e["Id"]
    except (ValueError, IndexError):
        return None
    return None


def _mark(srv, item_id, status, pos):
    uid = srv["user_id"]
    if status == "watched":
        _req(srv, "POST", f"/Users/{uid}/PlayedItems/{item_id}")
    elif status == "unwatched":
        _req(srv, "DELETE", f"/Users/{uid}/PlayedItems/{item_id}")
    else:
        _req(srv, "POST", f"/Users/{uid}/Items/{item_id}/UserData", {"PlaybackPositionTicks": int(pos * TICKS), "Played": False})


def _played(srv, item_id):
    """One item asked about directly: "played" (played or part played), "unplayed", or "gone" (not in the library
    any more). Anything else (the server not answering…) raises."""
    try:
        item = _req(srv, "GET", f"/Users/{srv['user_id']}/Items/{item_id}") or {}
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return "gone"
        raise
    ud = item.get("UserData") or {}
    return "played" if ud.get("Played") or (ud.get("PlaybackPositionTicks") or 0) > 0 else "unplayed"


# ---- Plex (its own API: tmdb:// guids, scrobble / unscrobble, the view offset for a resume point)

def _plex(srv, path, params=None):
    q = ("?" + urllib.parse.urlencode(params)) if params else ""
    req = urllib.request.Request(srv["url"].rstrip("/") + path + q, headers={
        "X-Plex-Token": srv["token"], "Accept": "application/json", "User-Agent": "Viewarr-Plugin/0.5 (+https://github.com/petebutty/viewarr-plugin)",
        "X-Plex-Client-Identifier": "viewarr-plugin", "X-Plex-Product": "Viewarr plugin"})
    raw = _fetch(req, 45)
    return (json.loads(raw.decode("utf-8")) if raw else {}).get("MediaContainer") or {}


def _plex_all(srv, path, params):
    """Every item of a Plex list, 500 at a time (a whole big library in one answer took longer than the timeout,
    through an outside address and a VPN)."""
    out, start = [], 0
    while True:
        page = _plex(srv, path, dict(params, **{"X-Plex-Container-Start": start, "X-Plex-Container-Size": 500}))
        items = page.get("Metadata") or []
        out += items
        start += len(items)
        total = page.get("totalSize") or page.get("size") or 0
        if not items or start >= total or len(items) < 500:
            return out


def _plex_tmdb(item):
    for g in item.get("Guid") or []:
        gid = g.get("id") or ""
        if gid.startswith("tmdb://"):
            try:
                return int(gid[7:])
            except ValueError:
                return None
    return None


def _plex_sections(srv):
    return [(d["key"], d.get("type")) for d in (_plex(srv, "/library/sections").get("Directory") or []) if d.get("type") in ("movie", "show")]


DATA_DIR = None  # set by server.py: where the big Plex lookup lists are kept between restarts
PLEX_INDEX_TTL = 24 * 3600
_building = {}   # (url, token end) → a Plex lookup list part way through being listed (see _plex_index)


def _index_name(srv):
    """The file a Plex server's lookup lists are kept in (in DATA_DIR)."""
    key = (srv.get("url"), (srv.get("token") or "")[-6:])
    return "plex_index_%s.json" % hashlib.sha1(("%s|%s" % key).encode()).hexdigest()[:12]


def sweep_indexes(keep, log=None):
    """Deletes the Plex lookup files no user's watch sync uses any more ([keep]: the file names still in use)."""
    if not DATA_DIR or not os.path.isdir(DATA_DIR):
        return 0
    n = 0
    for name in os.listdir(DATA_DIR):
        if name.startswith("plex_index_") and name.endswith(".json") and name not in keep:
            try:
                os.remove(os.path.join(DATA_DIR, name))
                n += 1
            except OSError:
                pass
    if n and log:
        log("watch sync: %d Plex lookup file(s) no longer used deleted" % n)
    return n


def _plex_index(srv):
    """Films and shows by TMDB id: {tmdb: ratingKey} each. Only needed to mark something not yet played on Plex; a big
    library (80,000 titles) takes minutes to list, so it's kept 24 hours, on disk too."""
    key = (srv["url"], srv["token"][-6:])
    hit = _index.get(key)
    if hit and time.time() - hit[0] < PLEX_INDEX_TTL:
        return hit[1], hit[2]
    path = os.path.join(DATA_DIR, _index_name(srv)) if DATA_DIR else None
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                at, mv, sh = json.load(f)
            if time.time() - at < PLEX_INDEX_TTL:
                movies = {int(k): v for k, v in mv.items()}
                shows = {int(k): v for k, v in sh.items()}
                _index[key] = (at, movies, shows)
                return movies, shows
        except Exception:
            pass
    # Listed a page at a time and carried on from where it stopped: a big library takes longer than one user's time
    # in a round (USER_BUDGET_S), so the list is finished over a few rounds instead of started again in each.
    part = _building.get(key)
    if not part or time.time() - part["began"] > PLEX_INDEX_TTL / 4:
        part = _building[key] = {"began": time.time(), "movies": {}, "shows": {}, "done": [], "pos": {}}
    for k, kind in _plex_sections(srv):
        if k in part["done"]:
            continue
        while True:
            start = part["pos"].get(k, 0)
            page = _plex(srv, f"/library/sections/{k}/all", {"type": 1 if kind == "movie" else 2, "includeGuids": 1,
                                                             "X-Plex-Container-Start": start, "X-Plex-Container-Size": 500})
            items = page.get("Metadata") or []
            for i in items:
                t = _plex_tmdb(i)
                if t:
                    part["movies" if kind == "movie" else "shows"][t] = i["ratingKey"]
            part["pos"][k] = start + len(items)
            total = page.get("totalSize") or page.get("size") or 0
            if not items or part["pos"][k] >= total or len(items) < 500:
                break
        part["done"].append(k)
    movies, shows = part["movies"], part["shows"]
    _building.pop(key, None)
    _index[key] = (time.time(), movies, shows)
    if path:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump([time.time(), movies, shows], f, separators=(",", ":"))
        except Exception:
            pass
    return movies, shows


def plex_state(srv):
    """Watched / part watched on Plex in the last 30 days (and anything on deck): {viewarr key: (status, pos, dur, when,
    ratingKey, title)}."""
    since = int(time.time()) - 30 * 86400
    items = {}
    for k, kind in _plex_sections(srv):
        for i in _plex_all(srv, f"/library/sections/{k}/all", {"type": 1 if kind == "movie" else 4, "includeGuids": 1,
                                                               "lastViewedAt>>": since}):
            items[i["ratingKey"]] = i
    for i in _plex(srv, "/library/onDeck").get("Metadata") or []:
        items.setdefault(i["ratingKey"], i)
    # The shows of the episodes here, looked up directly (just these, not the whole library).
    show_tmdb = {}
    need = sorted({str(i.get("grandparentRatingKey")) for i in items.values() if i.get("type") == "episode" and i.get("grandparentRatingKey")})
    for n in range(0, len(need), 50):
        for sh in _plex(srv, "/library/metadata/" + ",".join(need[n:n + 50]), {"includeGuids": 1}).get("Metadata") or []:
            show_tmdb[str(sh.get("ratingKey"))] = _plex_tmdb(sh)
    out = {}
    for i in items.values():
        dur = int((i.get("duration") or 0) / 1000)
        pos = int((i.get("viewOffset") or 0) / 1000)
        status = "watching" if pos > 0 else ("watched" if (i.get("viewCount") or 0) > 0 else None)
        if not status:
            continue
        when = int(i.get("lastViewedAt") or 0)
        if i.get("type") == "movie":
            t = _plex_tmdb(i)
            if t:
                out[f"tmdb_movie_{t}"] = (status, pos, dur, when, i["ratingKey"], i.get("title") or "")
        elif i.get("type") == "episode":
            t = show_tmdb.get(str(i.get("grandparentRatingKey")))
            s, e = i.get("parentIndex"), i.get("index")
            if t and s is not None and e is not None:
                out[f"tmdb_tv_{t}_s{int(s):02d}_e{int(e):02d}"] = (
                    status, pos, dur, when, i["ratingKey"], "%s S%02dE%02d" % (i.get("grandparentTitle") or "", int(s), int(e)))
    return out


def plex_find(srv, vkey):
    movies, shows = _plex_index(srv)
    parts = vkey.split("_")
    try:
        if vkey.startswith("tmdb_movie_"):
            return movies.get(int(parts[2]))
        if vkey.startswith("tmdb_tv_"):
            show = shows.get(int(parts[2]))
            if not show:
                return None
            season, ep = int(parts[3][1:]), int(parts[4][1:])
            for e in _plex_all(srv, f"/library/metadata/{show}/allLeaves", {}):
                if e.get("parentIndex") == season and e.get("index") == ep:
                    return e["ratingKey"]
    except (ValueError, IndexError):
        return None
    return None


def plex_played(srv, rk):
    """As _played, for Plex."""
    try:
        items = _plex(srv, f"/library/metadata/{rk}").get("Metadata") or []
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return "gone"
        raise
    if not items:
        return "gone"
    return "played" if (items[0].get("viewCount") or 0) > 0 or (items[0].get("viewOffset") or 0) > 0 else "unplayed"


def plex_mark(srv, rk, status, pos):
    base = {"key": rk, "identifier": "com.plexapp.plugins.library"}
    if status == "watched":
        _plex(srv, "/:/scrobble", base)
    elif status == "unwatched":
        _plex(srv, "/:/unscrobble", base)
    else:
        _plex(srv, "/:/progress", dict(base, time=int(pos * 1000), state="stopped"))


def _unwatched(entry, now):
    """A Viewarr entry as un-marked at [now]: its position goes, what describes the title stays."""
    out = {"status": "unwatched", "updated_at": now}
    for extra in ("title", "key", "type", "poster", "src"):
        if extra in entry:
            out[extra] = entry[extra]
    return out


def _server_usable(srv, sid, name, now, log):
    """False for a server to leave alone this round: an address that isn't http(s) (said once), or one that didn't
    answer lately and is still in its wait."""
    if not address_ok(srv.get("url")):
        if sid not in _bad_told:
            _bad_told.add(sid)
            if log:
                log("watch sync: %s has an address that isn't http or https; not synced" % name)
        return False
    return (_down.get(sid) or {}).get("until", 0) <= now


def _server_failed(sid, name, exc, log):
    """Counts a failure and sets the wait; only the first in a row is logged."""
    d = _down.setdefault(sid, {"fails": 0, "until": 0})
    d["fails"] += 1
    d["until"] = time.time() + backoff_s(d["fails"])
    if d["fails"] == 1 and log:
        log("watch sync: %s unreachable (%s); trying again in %d min, then less often until it's back"
            % (name, type(exc).__name__, backoff_s(1) // 60))


def _server_answered(sid, name, log):
    d = _down.pop(sid, None)
    if d and d.get("fails") and log:
        log("watch sync: %s is back (after %d failed attempt(s))" % (name, d["fails"]))


def sync_user(progress, servers, log=None, seen=None):
    """One user's sync with each of their servers. Returns (the updated Viewarr list, changed?, counts).
    [seen]: what each of this user's servers listed last time ({server id: {"at": s, "keys": {key: item id}}}),
    brought up to date here; without it nothing is ever taken as un-marked on a server."""
    global _deadline
    _deadline = time.time() + USER_BUDGET_S
    try:
        return _sync_user(progress, servers, log, seen)
    finally:
        _deadline = None


def _sync_user(progress, servers, log, seen):
    prog = dict(progress or {})
    changed = False
    pulled = pushed = 0
    now = int(time.time())
    for srv in servers:
        if not (srv.get("url") and srv.get("token") and (srv.get("user_id") or srv.get("kind") == "plex")):
            continue
        name = srv.get("name") or srv.get("kind") or "server"
        plex = srv.get("kind") == "plex"
        sid = _sid(srv)
        if not _server_usable(srv, sid, name, now, log):
            continue
        try:
            remote = plex_state(srv) if plex else server_state(srv)
        except Exception as exc:
            _server_failed(sid, name, exc, log)
            if isinstance(exc, _OutOfTime):
                break
            continue
        _server_answered(sid, name, log)
        # Server → Viewarr: newer there, for titles Viewarr already has (or another episode of a show it has). A show
        # only ever watched on the server stays there: Viewarr shows that server's own rows (otherwise
        # server watching turned up as blank IPTV cards).
        shows_here = {k.rsplit("_s", 1)[0] for k in prog if k.startswith("tmdb_tv_")}
        for k, (status, pos, dur, when, _iid, title) in remote.items():
            if k not in prog and not (k.startswith("tmdb_tv_") and k.rsplit("_s", 1)[0] in shows_here):
                continue
            mine = prog.get(k) or {}
            if when and when > int(mine.get("updated_at") or 0) + LEEWAY and \
                    (mine.get("status") != status or (status == "watching" and abs(int(mine.get("pos") or 0) - pos) > 30)):
                entry = {"status": status, "updated_at": when, "title": mine.get("title") or title}
                if status == "watching":
                    entry.update(pos=pos, dur=dur or int(mine.get("dur") or 0))
                if not mine:
                    entry["src"] = srv.get("kind") or "server"  # (taken from the server, never played in Viewarr)
                for extra in ("key", "type", "poster", "src"):
                    if extra in mine:
                        entry[extra] = mine[extra]
                prog[k] = entry
                changed = True
                pulled += 1
        # What this server listed last time and doesn't now, for titles Viewarr still has as watched or part watched:
        # un-marked there, perhaps (asked about one by one below). Those not got to this round are kept for the next.
        before = (seen or {}).get(sid) or {}
        was = before.get("keys") if isinstance(before.get("keys"), dict) else {}
        last_at = int(before.get("at") or 0)
        gone = {k for k in was if k not in remote and (prog.get(k) or {}).get("status") in ("watched", "watching")}
        listed = {k: t[4] for k, t in remote.items()}
        checks = 0
        out_of_time = False
        # Viewarr → server: newer here (or not there at all).
        for k, v in list(prog.items()):
            if not k.startswith("tmdb_"):
                continue
            status = v.get("status")
            mine_at = int(v.get("updated_at") or 0)
            theirs = remote.get(k)
            if theirs and theirs[3] + LEEWAY >= mine_at:
                continue
            if theirs and theirs[0] == status and (status != "watching" or abs(theirs[1] - int(v.get("pos") or 0)) <= 30):
                continue
            if not theirs and status == "unwatched":
                continue  # not played there either
            if k in gone and mine_at <= last_at + LEEWAY:
                # Listed there at the last sync, not now, and not touched in Viewarr since: the server is asked.
                # Unplayed there: un-marked, so it's un-marked here (it used to be marked watched there again).
                # Still played (only off the list: Plex lists the last 30 days) or gone from the library: as before.
                if checks >= MAX_CHECKS:
                    continue
                checks += 1
                try:
                    verdict = (plex_played if plex else _played)(srv, was[k])
                except _OutOfTime:
                    out_of_time = True
                    break
                except Exception:
                    continue  # (not known this round: asked again next time)
                gone.discard(k)
                if verdict == "unplayed":
                    prog[k] = _unwatched(v, now)
                    changed = True
                    pulled += 1
                    continue
                if verdict == "gone":
                    _note_missing(sid, k, now)
                    continue
            else:
                gone.discard(k)  # (changed in Viewarr since the last sync: the newer one, pushed below)
            if now - mine_at > 30 * 86400 and not theirs:
                continue  # (old history: not pushed into a library that never had it)
            if _is_missing(sid, k, now):
                continue  # (not in that library a little while ago, or it couldn't be marked: not tried every round)
            try:
                iid = theirs[4] if theirs else (plex_find(srv, k) if plex else _find(srv, k))
                if not iid:
                    _note_missing(sid, k, now)
                    continue
                (plex_mark if plex else _mark)(srv, iid, status, int(v.get("pos") or 0))
                pushed += 1
                if status == "unwatched":
                    listed.pop(k, None)
                # (A title marked there just now joins the memory only once the server lists it itself: if the mark
                # didn't take, its absence next round must not read as someone un-marking it.)
            except _OutOfTime:
                out_of_time = True
                break
            except Exception as exc:
                # Said once, then left for a while (the same title failed, and was logged, every round).
                _note_missing(sid, k, now, MARK_RETRY_S)
                if log:
                    log("watch sync: couldn't mark %s on %s (%s); not tried again for %d min"
                        % (k, name, type(exc).__name__, MARK_RETRY_S // 60))
        if seen is not None:
            # (Still to be asked about: kept as they were, with the old time, so they're asked next round.)
            carried = {k: was[k] for k in gone if k not in listed}
            seen[sid] = {"at": last_at if carried and last_at else now, "keys": dict(carried, **listed)}
        if out_of_time:
            break
    return prog, changed, (pulled, pushed)


def run(log=None):
    """Every user who switched it on: synced. Returns a short status."""
    from apps.accounts.models import UserAppData
    from django.db import close_old_connections

    close_old_connections()
    users = pulled = pushed = too_big = 0
    in_use = set()
    seen_all = _load_seen()
    seen_was = json.dumps(seen_all, sort_keys=True)
    seen_users = set()
    for row in UserAppData.objects.filter(key=SERVERS_KEY):
        servers = [s for s in ((row.value if isinstance(row.value, dict) else {}).get("servers") or []) if isinstance(s, dict)]
        if not servers:
            continue
        # What each of this user's servers listed last time; a server they've since removed is forgotten.
        seen = seen_all.setdefault(str(row.user_id), {})
        seen_users.add(str(row.user_id))
        for gone in set(seen) - {_sid(s) for s in servers}:
            del seen[gone]
        in_use |= {_index_name(s) for s in servers if s.get("kind") == "plex" and s.get("url") and s.get("token")}
        prog_row = UserAppData.objects.filter(user_id=row.user_id, key=PROGRESS_KEY).first()
        progress = prog_row.value if prog_row and isinstance(prog_row.value, dict) else {}
        new, changed, (a, b) = sync_user(progress, servers, log, seen)
        users += 1
        pulled += a
        pushed += b
        if changed:
            ours = {k: e for k, e in new.items() if progress.get(k) != e}
            if not _save_progress(row.user_id, progress, ours, log):
                too_big += 1
    close_old_connections()
    for uid in set(seen_all) - seen_users:
        del seen_all[uid]
    if json.dumps(seen_all, sort_keys=True) != seen_was:
        _save_seen(seen_all)
    sweep_indexes(in_use, log)
    out = {"users": users, "pulled": pulled, "pushed": pushed}
    if too_big:
        out["too_big"] = too_big
    return out


def _load_seen():
    """What every user's servers listed at their last sync (SEEN_FILE in DATA_DIR; read once, then kept here)."""
    global _seen
    if _seen is None:
        _seen = {}
        if DATA_DIR:
            try:
                with open(os.path.join(DATA_DIR, SEEN_FILE), encoding="utf-8") as f:
                    got = json.load(f)
                _seen = {str(u): v for u, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}
            except Exception:
                _seen = {}
    return _seen


def _save_seen(seen):
    if not DATA_DIR:
        return
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        path = os.path.join(DATA_DIR, SEEN_FILE)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(seen, f, separators=(",", ":"))
        os.replace(path + ".tmp", path)
    except OSError:
        pass  # (kept in memory all the same; written at the next change)


def _save_progress(user_id, before, ours, log=None):
    """The entries this sync took from the servers ([ours]) into the user's viewarr_vod_progress, re-read under a row
    lock just before saving: the servers can take a while to answer, and a TV may have saved its own progress in the
    meantime. An entry is taken only when the TV hasn't changed it since the sync read it ([before]), or when ours is
    newer. Returns False when the result is over Dispatcharr's limit (not saved, and said so in the log)."""
    from django.db import transaction
    from apps.accounts.models import UserAppData
    with transaction.atomic():
        row = UserAppData.objects.select_for_update().filter(user_id=user_id, key=PROGRESS_KEY).first()
        fresh = dict(row.value) if row is not None and isinstance(row.value, dict) else {}
        applied = 0
        for k, e in ours.items():
            cur = fresh.get(k)
            if cur == before.get(k) or int((cur or {}).get("updated_at") or 0) < int(e.get("updated_at") or 0):
                fresh[k] = e
                applied += 1
        if not applied:
            return True
        size = len(json.dumps(fresh, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if size > MAX_BYTES:
            if log:
                log("watch sync: user %s's watch progress is too big to save (%d KB, the limit is %d KB); %d update(s) "
                    "from the servers not saved" % (user_id, size // 1024, MAX_BYTES // 1024, applied))
            return False
        if row is None:
            UserAppData.objects.create(user_id=user_id, key=PROGRESS_KEY, value=fresh, byte_size=size)
        else:
            row.value = fresh
            row.byte_size = size
            row.save(update_fields=["value", "byte_size", "updated_at"])
    return True
