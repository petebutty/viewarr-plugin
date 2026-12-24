"""Best stream first: each channel's best stream put first in Dispatcharr, for every app and TV in the house.

Dispatcharr plays a channel's streams in their saved order and only moves on when one fails. Every round this ranks
the streams of each channel that has more than one, and puts the best first:

Each stream gets points, as in Sonarr's and Radarr's custom formats (settings since 0.6.17, set from Viewarr →
Settings → Live TV too), and the highest total goes first; ties keep the current order:

  * resolution: Dispatcharr's measured picture (Stream.stream_stats) when it has one, else the name's tag; no tag at
    all counts as FHD. FHD 30, HD 20, SD 10, 4K 0 to start (few channels have 4K, few lines carry it);
  * provider: points per M3U account ("points_providers": "Main=15, Backup=5"; none to start);
  * 50 / 60 fps (measured): 0 to start (more favours smooth sport);
  * played well on a TV this week: +5; failed lately (once in a day, three times in a week, a "dead" report from
    the TVs, three failed probes at night with no good one or good play since, or marked stale by Dispatcharr):
    -100. Health comes from each TV's ``viewarr_stream_health``, merged;
  * not measured yet while another of the channel's streams is: -25 (measured beats assumed).
The starting points give the order the plugin used before points (its old score × 5). A change of points reorders
every channel at the next round (the hour's hold is skipped once). Each stream's total and why go to every TV
(``viewarr_stream_scores``) for Viewarr's Source list.

A channel is only reordered when its best stream beats the current first by 5 points, and at most once an hour.
The order each channel had before the first change is kept in streamorder.json, so "Put stream order back" can undo
everything. Channels in Event Channel Managarr's groups are left alone, as are channels listed in the state file's
"keep" list (or carrying ``viewarr_keep_order`` in their custom properties, on Dispatcharr versions that have them),
and channels an admin set the best stream of by hand in the app (Source → hold OK; each admin's app data key
``viewarr_stream_pins``, {"pins": {channel id: stream id}}). Those are shared with every TV (pinned_channels) and
"Put stream order back" leaves them as set.
"""

import json
import os
import re
import time

HEALTH_KEY = "viewarr_stream_health"
PINS_KEY = "viewarr_stream_pins"
STATE_FILE = "streamorder.json"
SCORES_KEY = "viewarr_stream_scores"
# Every stream's points from the last plan (scores_of), for publish_scores.
LAST_SCORES = {}
_PUBLISHED = {"hash": None}
HOLD_S = 3600
DAY_S = 86400
WEEK_S = 7 * 86400
MIN_GAIN = 5

_UHD = re.compile(r"\b(4K|UHD|2160[PI]?)\b", re.I)
_FHD = re.compile(r"\b(FHD|1080[PI]?)\b", re.I)
_SD = re.compile(r"\b(SD|576[PI]?|480[PI]?)\b", re.I)
_HD = re.compile(r"\b(HD|720[PI]?)\b", re.I)


# ---- Ranking

# Points (configure(), from the plugin settings each round): setting "points_<key>", these to start.
DEFAULT_POINTS = {"fhd": 30, "hd": 20, "sd": 10, "uhd": 0, "fps50": 0, "ok": 5, "failed": -100, "unmeasured": -25}
POINTS = dict(DEFAULT_POINTS)
PROVIDER_POINTS = {}


def _int(value, default):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def parse_providers(text):
    """"Main=15, Backup=5" → {"main": 15, "backup": 5} (names as Dispatcharr shows them, any case)."""
    out = {}
    for part in str(text or "").replace("\n", ",").split(","):
        if "=" in part:
            name, _, pts = part.rpartition("=")
            if name.strip():
                out[name.strip().lower()] = _int(pts, 0)
    return out


def configure(settings):
    """The admin's points for this round; returns a signature (a change skips the hold once)."""
    global PROVIDER_POINTS
    s = settings or {}
    for k, d in DEFAULT_POINTS.items():
        POINTS[k] = _int(s.get("points_" + k), d)
    PROVIDER_POINTS = parse_providers(s.get("points_providers"))
    return json.dumps([POINTS, PROVIDER_POINTS], sort_keys=True)


def tier_from_name(name):
    """The quality tier a stream's name claims (word-boundary tags only, so "HD" inside a word doesn't count).

    A name with no tag at all counts as full HD, not HD: the main provider's streams are often untagged and are
    usually 1080p, and moving them behind a backup's "FHD" on a tag alone would swap a two-connection line for a
    one-connection one on most channels. The measured picture (stream_stats, once a stream has played) overrides
    the name either way, and a plain "HD" tag still counts as 720p.
    """
    if _UHD.search(name or ""):
        return 0.5
    if _FHD.search(name or ""):
        return 3
    if _SD.search(name or ""):
        return 1
    if _HD.search(name or ""):
        return 2
    return 3


def tier_from_height(height, width=0):
    """The tier for a measured picture (1080 → 3, 720 → 2, 576 → 1, 2160 → 0.5). Either side reaching the tier
    counts: a letterboxed film channel is sent full width with the black bars cut off (1920x800, 1280x534), and a
    4:3 one full height (1440x1080)."""
    if height >= 1800 or width >= 3200:
        return 0.5
    if height >= 1000 or width >= 1800:
        return 3
    if height >= 700 or width >= 1200:
        return 2
    return 1


def tier(stream):
    """Measured resolution first ("1920x1080" in stream_stats), the name otherwise."""
    stats = stream.stream_stats if isinstance(stream.stream_stats, dict) else {}
    res = str(stats.get("resolution") or "")
    m = re.match(r"^\s*(\d{3,4})\s*x\s*(\d{3,4})\s*$", res, re.I)
    if m:
        return tier_from_height(int(m.group(2)), int(m.group(1)))
    return tier_from_name(stream.name)


_RES = {3: ("FHD", "fhd"), 2: ("HD", "hd"), 1: ("SD", "sd"), 0.5: ("4K", "uhd")}


def fps50(stream):
    stats = stream.stream_stats if isinstance(stream.stream_stats, dict) else {}
    return _int(stats.get("source_fps"), 0) >= 48


def failed_lately(entry, now, stale):
    """Failed once in a day or three times in a week, marked stale, or failing the night's probes ("dead": the last
    try, however long ago) with no good play on a TV since."""
    entry = entry or {}
    fails = [t for t in entry.get("f", []) if now - t < WEEK_S]
    dead = entry.get("dead") or 0
    if dead and dead > (entry.get("ok") or 0):
        return True
    return bool(stale) or any(now - t < DAY_S for t in fails) or len(fails) >= 3


def breakdown(stream, entry, now, any_measured=False):
    """(total points, [(why, points)…]) for one stream; parts worth nothing are left out of the list."""
    label, key = _RES.get(tier(stream), ("FHD", "fhd"))
    parts = [(label, POINTS[key])]
    try:
        provider = (stream.m3u_account.name if stream.m3u_account_id else "").strip()
    except Exception:
        provider = ""
    if provider.lower() in PROVIDER_POINTS:
        parts.append((provider, PROVIDER_POINTS[provider.lower()]))
    if fps50(stream):
        parts.append(("50 fps", POINTS["fps50"]))
    if now - ((entry or {}).get("ok") or 0) < WEEK_S:
        parts.append(("played well", POINTS["ok"]))
    if failed_lately(entry, now, stream.is_stale):
        parts.append(("failed lately", POINTS["failed"]))
    if any_measured and not measured(stream):
        parts.append(("not measured", POINTS["unmeasured"]))
    parts = [(w, p) for w, p in parts if p]
    return sum(p for _, p in parts), parts


def score(stream, entry, now):
    return breakdown(stream, entry, now)[0]


# ---- Health from the TVs

def add_fail(bucket, when):
    """One failure time into a stream's health entry, ignoring repeats within a minute."""
    fails = bucket.setdefault("f", [])
    if all(abs(when - t) >= 60 for t in fails):
        fails.append(when)
        fails.sort()
        del fails[:-50]


def merge_health(values, now, extra_fails=None):
    """Every user's viewarr_stream_health value → {stream id: {"f": [times], "ok": last good}} for the house."""
    merged = {}
    for value in values:
        streams = (value or {}).get("streams") if isinstance(value, dict) else None
        for sid, h in (streams or {}).items():
            if not isinstance(h, dict):
                continue
            try:
                bucket = merged.setdefault(int(sid), {"f": [], "ok": 0})
            except (TypeError, ValueError):
                continue
            for t in h.get("f") or []:
                if isinstance(t, (int, float)) and now - t < WEEK_S:
                    add_fail(bucket, int(t))
            ok = h.get("ok") or 0
            if isinstance(ok, (int, float)):
                bucket["ok"] = max(bucket["ok"], int(ok))
    for sid, times in (extra_fails or {}).items():
        bucket = merged.setdefault(int(sid), {"f": [], "ok": 0})
        for t in times:
            if now - t < WEEK_S:
                add_fail(bucket, int(t))
    return merged


def house_health(now, extra_fails=None):
    from apps.accounts.models import UserAppData
    values = [row.value for row in UserAppData.objects.filter(key=HEALTH_KEY).only("value")]
    return merge_health(values, now, extra_fails)


_MEASURE = {}


def probe_dead(data_dir):
    """{stream id: last try} for streams failing the night's probes (measure.py beside this file, its probe_dead).
    Read here rather than taken from extra_fails, whose times only count for a day or a week."""
    if not data_dir:
        return {}
    try:
        if "mod" not in _MEASURE:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "viewarr_measure", os.path.join(os.path.dirname(os.path.abspath(__file__)), "measure.py"))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _MEASURE["mod"] = mod
        return _MEASURE["mod"].probe_dead(data_dir)
    except Exception:
        return {}


def mark_dead(health, dead):
    """The probes' failing streams into the house health, as "dead": last try (failed_lately)."""
    for sid, t in (dead or {}).items():
        health.setdefault(int(sid), {"f": [], "ok": 0})["dead"] = int(t or 0) or 1
    return health


# ---- What to leave alone

def managed_groups():
    """Event Channel Managarr's groups (lower case): it reorders and hides event channels itself."""
    try:
        from apps.plugins.models import PluginConfig
        conf = PluginConfig.objects.filter(key="event_channel_managarr", enabled=True).first()
        text = ((conf.settings or {}).get("channel_groups") if conf else "") or ""
        return {g.strip().lower() for g in str(text).split(",") if g.strip()}
    except Exception:
        return set()


def quiet_groups():
    """
    Groups whose channels are off air most of the time by nature (the owner, 2026-11-19): Event Channel Managarr's
    event groups, plus the plugin setting "Groups never reported" (default "Club TV"). Their streams are never marked
    as failing, never measured, and dead-stream reports about them are logged only; the TVs get the list too
    (viewarr_house "quiet_channels") so they don't report them in the first place. Lower case, stripped.
    """
    names = set(managed_groups())
    try:
        from apps.plugins.models import PluginConfig
        conf = PluginConfig.objects.filter(key="viewarr").first()
        text = ((conf.settings or {}).get("quiet_groups") if conf else None)
        if text is None:
            text = "Club TV"
        names |= {g.strip().lower() for g in str(text).replace("\n", ",").split(",") if g.strip()}
    except Exception:
        names.add("club tv")
    return names


def tunarr_channel_ids():
    """
    Channels fed only by a Tunarr account (an M3U account named "Tunarr"): Tunarr runs on the owner's own server, so
    when one of its channels won't play it's Tunarr that's down, never the stream (the owner, 2026-11-19).
    """
    from apps.channels.models import ChannelStream
    ids, others = set(), set()
    for cid, acc in ChannelStream.objects.values_list("channel_id", "stream__m3u_account__name"):
        (ids if "tunarr" in (acc or "").lower() else others).add(cid)
    return ids - others


def quiet_channel_ids(groups=None):
    """The ids of every channel in the quiet groups, and every Tunarr channel wherever it's grouped."""
    from apps.channels.models import Channel
    groups = quiet_groups() if groups is None else groups
    out = set(tunarr_channel_ids())
    if groups:
        out |= {c.id for c in Channel.objects.select_related("channel_group").only("id", "channel_group__name")
                if (getattr(c.channel_group, "name", "") or "").strip().lower() in groups}
    return sorted(out)


def pinned_channels():
    """Every admin's channels with a best stream set by hand: {channel id: stream id}. The newest list wins a clash.
    Only admins' lists count: only an admin can change a channel's streams in Dispatcharr."""
    try:
        from apps.accounts.models import UserAppData
        rows = UserAppData.objects.filter(key=PINS_KEY, user__user_level__gte=10).order_by("updated_at").only("value")
    except Exception:
        return {}
    out = {}
    for row in rows:
        pins = (row.value or {}).get("pins") if isinstance(row.value, dict) else None
        if not isinstance(pins, dict):
            continue
        for cid, sid in pins.items():
            try:
                out[int(cid)] = int(sid)
            except (TypeError, ValueError):
                continue
    return out


def keep_order(channel, state, pinned=None):
    """True when the owner asked for this channel's order to stay as it is (or an admin set its best stream)."""
    if channel.id in set(state.get("keep") or []):
        return True
    if channel.id in (pinned if pinned is not None else pinned_channels()):
        return True
    props = getattr(channel, "custom_properties", None)
    return isinstance(props, dict) and bool(props.get("viewarr_keep_order"))


# ---- State file

def _path(data_dir):
    return os.path.join(data_dir, STATE_FILE)


def load_state(data_dir):
    if not data_dir:
        return {}
    try:
        with open(_path(data_dir), encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except Exception:
        return {}


def save_state(data_dir, state):
    if not data_dir:
        return
    os.makedirs(data_dir, exist_ok=True)
    tmp = _path(data_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp, _path(data_dir))


def reordered_this_week(state, now):
    times = [t for t in state.get("changes") or [] if now - t < WEEK_S]
    state["changes"] = times
    return len(times)


# ---- The plan

def _links_by_channel():
    """{channel: [ChannelStream in current order]} for every channel with two or more streams."""
    from django.db.models import Count
    from apps.channels.models import Channel, ChannelStream
    channels = list(Channel.objects.annotate(n=Count("streams")).filter(n__gte=2).select_related("channel_group"))
    links = {}
    rows = ChannelStream.objects.filter(channel__in=channels).select_related("stream", "stream__m3u_account").order_by("channel_id", "order", "id")
    for cs in rows:
        links.setdefault(cs.channel_id, []).append(cs)
    return [(c, links.get(c.id, [])) for c in channels if len(links.get(c.id, [])) >= 2]


def measured(stream):
    """True when Dispatcharr has a measured picture size for the stream (the proxy's stats, or the night measuring)."""
    stats = stream.stream_stats if isinstance(stream.stream_stats, dict) else {}
    return bool(stats.get("resolution"))


def rank(links, health, now):
    """
    The channel's links best first; ties keep their current order. Returns [(score, link)].

    Measured beats assumed: once any of the channel's streams has a measured picture size, one that hasn't been
    measured yet loses the "not measured" points, so a main provider's measured 576p copy isn't swapped for a
    backup's untagged copy nobody has looked at. Once the backup is measured too, the better picture wins.
    """
    any_measured = any(measured(cs.stream) for cs in links)
    scored = [(breakdown(cs.stream, health.get(cs.stream_id), now, any_measured)[0], cs) for cs in links]
    return sorted(scored, key=lambda x: (-x[0], x[1].order, x[1].id))


def scores_of(links, health, now):
    """{stream id: [total, "FHD 30 · Main 15"]} for the TVs' Source list."""
    any_measured = any(measured(cs.stream) for cs in links)
    out = {}
    for cs in links:
        total, parts = breakdown(cs.stream, health.get(cs.stream_id), now, any_measured)
        out[str(cs.stream_id)] = [total, " · ".join("%s %+d" % (w, p) for w, p in parts)]
    return out


def spread(ranked):
    """
    Second place goes to the best stream from a provider other than the first's (the rest keep their rank), so a
    client bumped off the first stream's provider when its line is busy lands on the best copy elsewhere, not on
    another copy of the same busy provider. Only Viewarr asks live which lines are free; Dispatcharr's own failover
    and plain M3U players go down this list in order.
    """
    if len(ranked) < 3:
        return ranked
    first_acc = ranked[0][1].stream.m3u_account_id
    for i in range(1, len(ranked)):
        if ranked[i][1].stream.m3u_account_id != first_acc:
            return ranked[:1] + [ranked[i]] + ranked[1:i] + ranked[i + 1:]
    return ranked


def _proposal(channel, links, health, now, state, fresh=False):
    """What to do with one channel: a dict when it should be reordered, else None. [fresh]: the admin's choices
    changed, so the hour's hold doesn't count this round."""
    ranked = spread(rank(links, health, now))
    best_score, best = ranked[0]
    current = links[0]
    touched = (state.get("channels") or {}).get(str(channel.id)) or {}
    if not fresh and now - (touched.get("changed_at") or 0) < HOLD_S:
        return None
    if best.id == current.id:
        # First place right already: second place still moves when it should be another provider's best (spread).
        if len(ranked) < 3 or ranked[1][1].id == links[1].id:
            return None
        return {
            "channel_id": channel.id, "name": channel.name,
            "current_first": current.stream.name, "proposed_first": best.stream.name,
            "second": ranked[1][1].stream.name, "gain": 0,
            "order": [cs.stream_id for _, cs in ranked], "was": [cs.stream_id for cs in links],
            "links": [cs for _, cs in ranked],
        }
    current_score = next(s for s, cs in ranked if cs.id == current.id)
    if best_score - current_score < MIN_GAIN:
        return None
    return {
        "channel_id": channel.id, "name": channel.name,
        "current_first": current.stream.name, "proposed_first": best.stream.name,
        "gain": round(best_score - current_score, 1),
        "order": [cs.stream_id for _, cs in ranked], "was": [cs.stream_id for cs in links],
        "links": [cs for _, cs in ranked],
    }


def plan(data_dir=None, now=None, extra_fails=None, fresh=False):
    """The channels that would be reordered now, without changing anything (also the dry-run entry point)."""
    now = now or int(time.time())
    state = load_state(data_dir)
    health = mark_dead(house_health(now, extra_fails), probe_dead(data_dir))
    skip_groups = managed_groups()
    quiet = quiet_groups()
    pinned = pinned_channels()
    out = []
    scores = {}
    for channel, links in _links_by_channel():
        group = (channel.channel_group.name if channel.channel_group_id else "") or ""
        # A quiet group (club TV): ordered by quality only; being off air isn't a fail.
        own_health = {} if group.strip().lower() in quiet else health
        # (Every channel's points for the TVs' Source list, the ones left alone too.)
        scores.update(scores_of(links, own_health, now))
        # (Stripped: a Dispatcharr group name can carry a trailing space, the settings text can't.)
        if group.strip().lower() in skip_groups or keep_order(channel, state, pinned):
            continue
        p = _proposal(channel, links, own_health, now, state, fresh)
        if p:
            out.append(p)
    LAST_SCORES.clear()
    LAST_SCORES.update(scores)
    return out


def publish_scores(log=None):
    """Every stream's points and why ({"at", "scores": {stream id: [total, why]}}) to every active user, when changed."""
    if not LAST_SCORES:
        return
    from django.contrib.auth import get_user_model
    from apps.accounts.models import UserAppData
    body = json.dumps(LAST_SCORES, sort_keys=True, separators=(",", ":"))
    if body == _PUBLISHED["hash"]:
        return
    value = {"at": int(time.time()), "scores": dict(LAST_SCORES)}
    size = len(json.dumps(value, separators=(",", ":")).encode("utf-8"))
    if size > 120_000:
        if log:
            log("Best stream first: stream points too big to share (%d bytes)" % size)
        return
    for user in get_user_model().objects.filter(is_active=True).only("id"):
        UserAppData.objects.update_or_create(user=user, key=SCORES_KEY, defaults={"value": value, "byte_size": size})
    _PUBLISHED["hash"] = body


# ---- Applying and undoing

def _write_order(links, order):
    """ChannelStream.order = 0..n in the given stream order (the same bulk update Dispatcharr's own API uses)."""
    from apps.channels.models import ChannelStream
    by_stream = {cs.stream_id: cs for cs in links}
    to_update = []
    for i, sid in enumerate(order):
        cs = by_stream.get(sid)
        if cs is not None and cs.order != i:
            cs.order = i
            to_update.append(cs)
    if to_update:
        ChannelStream.objects.bulk_update(to_update, ["order"])


def apply(data_dir, log=None, extra_fails=None, sig=None):
    """One round: reorder what the plan says and remember each channel's original order. Returns the count.
    [sig]: configure()'s signature; a different one from last round's lets every channel move now."""
    now = int(time.time())
    fresh = sig is not None and load_state(data_dir).get("choices") != sig
    proposals = plan(data_dir, now, extra_fails, fresh)
    if not proposals:
        if fresh:
            state = load_state(data_dir)
            state["choices"] = sig
            save_state(data_dir, state)
        return 0
    state = load_state(data_dir)
    if sig is not None:
        state["choices"] = sig
    channels = state.setdefault("channels", {})
    for p in proposals:
        _write_order(p["links"], p["order"])
        entry = channels.setdefault(str(p["channel_id"]), {"original": p["was"], "name": p["name"]})
        entry["changed_at"] = now
        entry["first"] = p["proposed_first"]
        state.setdefault("changes", []).append(now)
    reordered_this_week(state, now)
    save_state(data_dir, state)
    if log:
        log("Best stream first: %d channels reordered" % len(proposals))
    return len(proposals)


def reset(data_dir):
    """Put every touched channel back to the order it had before the plugin first changed it; forget the state."""
    from apps.channels.models import ChannelStream
    state = load_state(data_dir)
    restored = 0
    pinned = pinned_channels()
    for cid, entry in (state.get("channels") or {}).items():
        # (A channel an admin set the best stream of by hand stays as set.)
        if int(cid) in pinned:
            continue
        links = list(ChannelStream.objects.filter(channel_id=int(cid)))
        original = [sid for sid in entry.get("original") or [] if any(cs.stream_id == sid for cs in links)]
        # Streams added since go after the original ones, in their current order.
        original += [cs.stream_id for cs in sorted(links, key=lambda x: x.order) if cs.stream_id not in original]
        _write_order(links, original)
        restored += 1
    save_state(data_dir, {"keep": state.get("keep") or []})
    return restored


def run_round(data_dir, log=None, extra_fails=None, settings=None):
    """Called by the service each round. Returns {"reordered": this round, "week": the last seven days}."""
    sig = configure(settings) if settings is not None else None
    n = apply(data_dir, log, extra_fails, sig)
    try:
        publish_scores(log)
    except Exception as exc:
        if log:
            log("Best stream first: sharing stream points failed: %s" % exc)
    state = load_state(data_dir)
    week = reordered_this_week(state, int(time.time()))
    return {"reordered": n, "week": week}
