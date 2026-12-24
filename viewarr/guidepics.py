"""Guide pictures: one list of programme pictures for the house's main channel groups, for Viewarr's TV guide.

Without it each TV asks the server for every channel's programmes separately, screen by screen, to find their pictures
(thousands of requests an hour while the guide is scrolled, all of them again after every restart). Here the server
works it out once: the programmes from an hour ago to 30 hours ahead on the channels of the chosen groups, each with its
picture, written to every user's app data (viewarr_guide_pictures). The TVs read it when its "at" changes and look
pictures up from it; channels outside the groups they still look up themselves.

Shape (kept small: Dispatcharr allows 128 KiB per app value):
    {"v": 1, "at": <written>, "from": <epoch s>, "to": <epoch s>,
     "x": [[<prefix>, <suffix>], ...]          (one per image server: the start and end its addresses share),
     "u": [<picture address with its server's prefix and suffix taken off>, ...],
     "g": [<index into x, for each of u>, ...],
     "c": {<guide tvg_id>: [<start, minutes after "from">, <index into u>, ...], ...}}
    Every channel of the groups is in "c"; one with no pictures has an empty list (nothing to look for).
    A picture is x[g[i]][0] + u[i] + x[g[i]][1].
"""
import json
import time

KEY = "viewarr_guide_pictures"
DEFAULT_GROUPS = "Entertainment, Movies, Sports, Kids, News"
BEFORE_S = 3600
AHEAD_S = 30 * 3600
# Rebuilt when the guide changes, else once an hour (the window moves on), so the TVs read it again about hourly.
REBUILD_S = 3600
# Under Dispatcharr's per-app limit (128 KiB), with room to spare: past this the window is shortened.
MAX_BYTES = 120_000

_LAST = {"key": None, "at": 0.0, "bytes": 0, "channels": 0, "pictures": 0}


def _picture(cp):
    if isinstance(cp, str):
        try:
            cp = json.loads(cp)
        except ValueError:
            cp = {}
    if not isinstance(cp, dict):
        return None
    url = cp.get("icon")
    if not url:
        images = cp.get("images") or []
        first = images[0] if images and isinstance(images[0], dict) else {}
        url = first.get("url")
    return url.strip() if isinstance(url, str) and url.strip() else None


def _common(urls):
    """The start and end every address shares (most are the same image server's), so each is stored once."""
    if not urls:
        return "", ""
    lo, hi = min(urls), max(urls)
    n = 0
    while n < len(lo) and n < len(hi) and lo[n] == hi[n]:
        n += 1
    prefix = lo[:n]
    rev = [u[::-1] for u in urls]
    lo, hi = min(rev), max(rev)
    m = 0
    while m < len(lo) and m < len(hi) and lo[m] == hi[m]:
        m += 1
    suffix = lo[:m][::-1]
    # (Never overlapping in the shortest address.)
    shortest = min(len(u) for u in urls)
    if len(prefix) + len(suffix) > shortest:
        suffix = suffix[len(prefix) + len(suffix) - shortest:]
    return prefix, suffix


def _build(groups, lineup, now, ahead_s):
    from apps.channels.models import Channel
    from apps.epg.models import EPGData, ProgramData
    from datetime import datetime, timezone

    wanted = {g.strip().lower() for g in groups if g.strip()}
    epg_ids = set()
    for cid, epg, group in Channel.objects.filter(is_radio=False).exclude(epg_data_id=None).values_list(
            "id", "epg_data_id", "channel_group__name"):
        if group and group.strip().lower() in wanted and (lineup is None or cid in lineup):
            epg_ids.add(epg)
    tvg = dict(EPGData.objects.filter(id__in=epg_ids).values_list("id", "tvg_id"))
    # (On a whole minute, so each programme's start is a whole number of minutes after it.)
    start = (int(now) - BEFORE_S) // 60 * 60
    utc = lambda s: datetime.fromtimestamp(s, timezone.utc)
    rows = ProgramData.objects.filter(epg_id__in=epg_ids, end_time__gt=utc(start), start_time__lt=utc(int(now) + ahead_s)) \
        .order_by("epg_id", "start_time").values_list("epg_id", "start_time", "custom_properties")
    found = []
    for epg, st, cp in rows.iterator():
        url = _picture(cp)
        key = tvg.get(epg)
        if url and key:
            found.append((key, int(st.timestamp()), url))
    # Each image server's addresses share a start and an end (two servers in a UK guide: Sky's and Virgin's).
    by_server = {}
    for u in {u for _, _, u in found}:
        by_server.setdefault(_server(u), []).append(u)
    servers = sorted(by_server)
    fixes = [_common(sorted(by_server[h])) for h in servers]
    server_index = {h: i for i, h in enumerate(servers)}
    # Every channel of the groups is listed, those with no pictures as an empty list: the TVs then know there's none
    # to look for, rather than asking the server about it screen after screen.
    index, urls, which = {}, [], []
    chans = {k: [] for k in tvg.values() if k}
    for key, st, url in found:
        i = index.get(url)
        if i is None:
            g = server_index[_server(url)]
            prefix, suffix = fixes[g]
            i = index[url] = len(urls)
            urls.append(url[len(prefix):len(url) - len(suffix)])
            which.append(g)
        chans[key].extend([(st - start) // 60, i])
    return {"v": 1, "from": start, "to": int(now) + ahead_s, "x": [list(f) for f in fixes], "u": urls, "g": which, "c": chans}


def _server(url):
    """scheme://host of an address (the part before its path)."""
    head, _, rest = url.partition("://")
    return head + "://" + rest.split("/", 1)[0]


def run(settings, lineup, guide_stamp, log=None):
    """One round: rebuilt and written to every active user when the guide changed or an hour has gone by. Returns a
    short status for the round's log line. A round that keeps the stored list still hands it to any user who has
    none yet."""
    out = _round(settings, lineup, guide_stamp, log)
    try:
        _fill_new_users(log)
    except Exception as exc:  # (never allowed to spoil the round's result)
        if log:
            log("guide pictures: couldn't copy the list to new users (%s)" % str(exc)[:160])
    return out


def _fill_new_users(log=None):
    """Anyone active with no guide pictures yet (an account made since the last write) gets a copy of the newest stored one,
    so they needn't wait for the next rebuild (up to an hour). One small query a round when nobody's missing; no outside request."""
    from django.contrib.auth import get_user_model
    from apps.accounts.models import UserAppData
    missing = list(get_user_model().objects.filter(is_active=True).exclude(app_data_entries__key=KEY)
                   .values_list("id", flat=True))
    if not missing:
        return 0
    newest = UserAppData.objects.filter(key=KEY).order_by("-updated_at").first()
    if newest is None:
        return 0
    n = 0
    for uid in missing:
        _, made = UserAppData.objects.get_or_create(user_id=uid, key=KEY, defaults={"value": newest.value, "byte_size": newest.byte_size})
        n += 1 if made else 0
    if n and log:
        log("guide pictures: copied to %d new user(s)" % n)
    return n


def _round(settings, lineup, guide_stamp, log=None):
    groups = [g for g in (settings.get("guide_picture_groups") or DEFAULT_GROUPS).split(",")]
    key = (guide_stamp, tuple(sorted(g.strip().lower() for g in groups)), tuple(sorted(lineup)) if lineup else None)
    now = time.time()
    if key == _LAST["key"] and now - _LAST["at"] < REBUILD_S:
        return {"channels": _LAST["channels"], "pictures": _LAST["pictures"], "bytes": _LAST["bytes"], "kept": True}
    # (How far ahead: the "guide_pictures_hours" setting, since 0.6.16; still shortened below to fit.)
    try:
        ahead = max(6, min(int(float(str(settings.get("guide_pictures_hours") or AHEAD_S // 3600))), 72)) * 3600
    except ValueError:
        ahead = AHEAD_S
    while True:
        value = _build(groups, lineup, now, ahead)
        value["at"] = int(now)
        size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if size <= MAX_BYTES or ahead <= 6 * 3600:
            break
        ahead -= 6 * 3600
    if size > MAX_BYTES:
        if log:
            log("guide pictures: too big even for 6 hours (%d bytes), not written" % size)
        return {"error": "too big (%d bytes)" % size}
    _write(value, size)
    _LAST.update(key=key, at=now, bytes=size, channels=len(value["c"]), pictures=len(value["u"]))
    if log:
        log("guide pictures: %d channels, %d pictures, %d hours ahead, %d bytes" % (
            len(value["c"]), len(value["u"]), ahead // 3600, size))
    return {"channels": len(value["c"]), "pictures": len(value["u"]), "bytes": size, "hours": ahead // 3600}


def _write(value, size):
    from django.contrib.auth import get_user_model
    from apps.accounts.models import UserAppData
    for user in get_user_model().objects.filter(is_active=True).only("id"):
        UserAppData.objects.update_or_create(user=user, key=KEY, defaults={"value": value, "byte_size": size})


def clear():
    """Switched off: the stored lists go, so no TV keeps using an old one."""
    from apps.accounts.models import UserAppData
    UserAppData.objects.filter(key=KEY).delete()
    _LAST.update(key=None, at=0.0)
