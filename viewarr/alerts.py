"""Live score alerts for Viewarr (Stage 6, 2026-11-17).

While a game somebody in the house follows (a followed team or league) is live or about to kick off, the service
checks just those leagues' ESPN scoreboards every ~45 seconds (instead of every full round) and notes what changed:
kick-off, a goal / score change, half-time, full time. The last half hour's alerts go to every user's app data (key
``viewarr_alerts``); Viewarr polls it while one of its user's teams or leagues is playing and shows a small banner on
whichever TV is on. Each TV keeps only the alerts for what its user follows.

A scoreboard that fails is left alone for a while, longer each time (see BACKOFF_S), and a live score that can't be
read any more is dropped after 5 minutes rather than shown as it last stood.
"""

import json
import time
import urllib.error
import urllib.request

ESPN = ""  # the sports data address the admin added (server.apply_sources); empty: no score checks
KEY = "viewarr_alerts"
KEEP_S = 30 * 60
TIMEOUT_S = 5            # a source that doesn't answer mustn't hold the service's loop
AHEAD_S = 600            # a game not started yet is watched from 10 minutes before its start time...
PRE_MAX_S = 4 * 3600     # ...until 4 hours after it (the round's own state can be half an hour old)
LIVE_STALE_S = 5 * 60    # a live score not seen again for this long is no longer shown as live
LATE_S = 5 * 60
# After a scoreboard fails: how long that league is left alone, longer each time (2026-12-22: the source answered
# 403 for hours and was asked again every 45 seconds, about 1,900 times in 9 hours).
BACKOFF_S = (120, 300, 900, 1800)
RETRY_AFTER_MAX_S = 3600

_prev = {}      # game id → (state, home score, away score, short detail, when last seen)
_events = []    # newest last: {"id","game","at","kind","text","home","away","league"}
_live = {}      # game id → its score now, for the ticker's Live scores: {"text","detail","lp","teams","at"}
_seen = {}      # game id → when its live score was last read (a _live entry's "at" is when it last changed)
_down = {}      # game id → a lower score seen once (taken as the score when the next check says the same)
_back = {}      # league → {"fails", "next", "said"}: scoreboards that failed, and when each is tried again


def _fetch(lp):
    if not ESPN:
        return {}
    req = urllib.request.Request(f"{ESPN}/{lp}/scoreboard", headers={"User-Agent": "Viewarr-Plugin/0.5 (+https://github.com/petebutty/viewarr-plugin)", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.loads(r.read().decode("utf-8"))


def _retry_after(exc):
    """Seconds the source asked to be left alone (its Retry-After, a number or a date), else 0."""
    try:
        raw = (exc.headers.get("Retry-After") or "").strip()
    except Exception:
        return 0
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        return max(0, int(parsedate_to_datetime(raw).timestamp() - time.time()))
    except Exception:
        return 0


def _failed(lp, now, what, wait_for=0, log=None, say=True):
    """A league's scoreboard failed: left alone for 2, 5, 15, then 30 minutes (longer when the source says so).
    Only the first failure is logged, not every try after it."""
    b = _back.setdefault(lp, {"fails": 0, "next": 0.0, "said": False})
    b["fails"] += 1
    wait = max(BACKOFF_S[min(b["fails"], len(BACKOFF_S)) - 1], min(wait_for or 0, RETRY_AFTER_MAX_S))
    b["next"] = now + wait
    if say and not b["said"]:
        b["said"] = True
        if log:
            log("alerts: %s scoreboard failed: %s; next try in %d min (longer each time it fails)" % (lp, what, round(wait / 60)))
    return wait


def _answered(lp, log=None):
    b = _back.pop(lp, None)
    if b and b["said"] and log:
        log("alerts: %s scoreboard answering again (after %d failed tries)" % (lp, b["fails"]))


def _side(comp, where):
    for c in comp.get("competitors") or []:
        if c.get("homeAway") == where:
            t = c.get("team") or {}
            return (t.get("shortDisplayName") or t.get("displayName") or t.get("name") or ""), str(c.get("score") or "0")
    return "", "0"


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def watch_list(games, now):
    """The games worth checking quickly now: live, or from 10 minutes before the start time until 4 hours after it.
    (A game the last round still had as not started stays on the list after its start time: rounds can be half an
    hour apart, and the scoreboard itself says whether it's under way. It used to leave the list the moment its
    start time passed, so the kick-off and early goals were missed.)"""
    out = {}
    for gid, g in games.items():
        if not isinstance(g, dict) or not g.get("lp"):
            continue
        state = g.get("state")
        if state == "in" or (state == "pre" and -PRE_MAX_S < _num(g.get("start")) - now < AHEAD_S):
            out[gid] = g
    return out


def _prune(now):
    """Old alerts and scores dropped; True when that changed what's stored for the TVs. A finished game's score
    stays half an hour; a live one that hasn't been read again for 5 minutes goes (the source failing, or the game
    no longer watched), so no TV shows a frozen score as live."""
    n = len(_events)
    _events[:] = [e for e in _events if now - e["at"] < KEEP_S][-40:]
    changed = len(_events) != n
    for gid, v in list(_live.items()):
        if (v.get("state") == "post" and now - v["at"] > KEEP_S) or \
                (v.get("state") != "post" and now - _seen.get(gid, v["at"]) > LIVE_STALE_S):
            _live.pop(gid, None)
            _seen.pop(gid, None)
            changed = True
    return changed


def check(games, log=None):
    """One quick look at the live games' scoreboards; returns True when there is something new to publish (new
    alerts, a changed live score, or old ones that have gone)."""
    now = time.time()
    # (Games no longer in the round's results are forgotten, so this never grows.)
    for gid in [g for g in _prev if g not in games]:
        _prev.pop(gid, None)
        _down.pop(gid, None)
    for lp in [k for k, b in _back.items() if now - b["next"] > 6 * 3600]:
        _back.pop(lp, None)  # (a league nothing has been watched in since: forgotten)
    new = _prune(now)
    live = watch_list(games, now)
    if not live:
        return new
    leagues = sorted({g["lp"] for g in live.values()})
    for i, lp in enumerate(leagues):
        if lp in _back and now < _back[lp]["next"]:
            continue  # (failed lately: left alone until its next try)
        try:
            board = _fetch(lp)
        except urllib.error.HTTPError as exc:
            wait = _retry_after(exc)
            if exc.code in (403, 429):
                # Refused or told to slow down: every league is at the same address, so the rest of this check is
                # skipped and they wait as long as this one (asking each in turn would only be refused again).
                rest = [x for x in leagues[i + 1:] if not (x in _back and now < _back[x]["next"])]
                _failed(lp, now, "HTTP %d%s" % (exc.code, "; the other leagues wait too" if rest else ""), wait, log)
                for other in rest:
                    _failed(other, now, "", wait, say=False)
                break
            _failed(lp, now, "HTTP %d" % exc.code, wait, log)
            continue
        except Exception as exc:
            _failed(lp, now, type(exc).__name__, 0, log)
            continue
        _answered(lp, log)
        for ev in board.get("events") or []:
            gid = str(ev.get("id") or "")
            if gid not in live:
                continue
            comp = (ev.get("competitions") or [{}])[0]
            st = ((comp.get("status") or ev.get("status") or {}).get("type") or {})
            state, short = st.get("state") or "", st.get("shortDetail") or st.get("detail") or ""
            home, hs = _side(comp, "home")
            away, aw = _side(comp, "away")
            before = _prev.get(gid)
            _prev[gid] = (state, hs, aw, short, now)
            # The state as the scoreboard has it now goes back into the round's games, so the next checks work from
            # it (a game that has started stays watched as live; a finished one leaves the list).
            if state in ("pre", "in", "post"):
                live[gid]["state"] = state
            # (The score as it stands, for the ticker: live games only; a finished one stays 30 minutes.)
            if state == "in" or (state == "post" and before is not None and before[0] == "in"):
                _seen[gid] = now
                was = _live.get(gid) or {}
                entry = {"text": "%s %s–%s %s" % (home, hs, aw, away), "detail": short, "lp": live[gid].get("lp") or "",
                         "teams": [live[gid].get("home") or "", live[gid].get("away") or ""], "at": int(now), "state": state}
                # (Only a change is news: the same score read again isn't written to every user again.)
                if any(was.get(k) != entry[k] for k in ("text", "detail", "state")):
                    _live[gid] = entry
                    new = True
            if before is None:
                continue  # first sight this run: nothing to compare with
            b_state, b_hs, b_aw, b_short, b_seen = before
            score = "%s %s–%s %s" % (home, hs, aw, away)
            kind = text = None
            # By sport (no "GOAL!" alert for every basket): goals for football and
            # hockey; touchdowns / field goals for American football; runs for baseball; no scoring alerts at all for
            # basketball (it scores every minute), just the start, half-time and the result.
            sport = (live[gid].get("lp") or "").split("/")[0]
            start_word = {"basketball": "Tip-off", "hockey": "Puck drop", "baseball": "First pitch"}.get(sport, "Kick-off")
            end_word = "Full time" if sport in ("soccer", "rugby", "rugby-league") else "Final"
            half = short.upper().startswith("HT") or short.lower().startswith("halftime")
            b_half = b_short.upper().startswith("HT") or b_short.lower().startswith("halftime")
            try:
                d_home, d_away = int(hs) - int(b_hs), int(aw) - int(b_aw)
            except (TypeError, ValueError):
                d_home = d_away = 0
            if state == "in" and (d_home < 0 or d_away < 0) and d_home <= 0 and d_away <= 0:
                # A score that went down (a goal ruled out, or an older answer from the source) is no alert. It is
                # taken as the score once a second check says the same; until then the higher one is kept, so the
                # same goal isn't announced again when an older answer was the cause.
                if _down.get(gid) != (hs, aw):
                    _down[gid] = (hs, aw)
                    _prev[gid] = (state, b_hs, b_aw, short, now)
            else:
                _down.pop(gid, None)
            if b_state == "pre" and state == "in":
                # Only when it has really just started: the game was seen not started in the last few minutes, or
                # its start time has only just passed. Found already well under way (no checks for a while): no
                # "Kick-off" an hour late; its score is in the live scores.
                if now - b_seen <= LATE_S or now - _num(live[gid].get("start")) <= LATE_S:
                    kind, text = "kickoff", "%s: %s v %s" % (start_word, home, away)
            elif state == "in" and (d_home > 0 or d_away > 0) and sport != "basketball":
                scorer, gain = (home, d_home) if d_home > 0 else (away, d_away)
                if sport in ("soccer", "hockey"):
                    word = "GOAL!"
                elif sport == "football":
                    word = "TOUCHDOWN!" if gain >= 6 else "Field goal" if gain == 3 else "Score"
                elif sport == "baseball":
                    word = "Run%s" % ("s" if gain > 1 else "")
                else:
                    word = "Score"
                kind, text = "goal", "%s %s · %s%s" % (word, scorer, score, (" (%s)" % short) if short else "")
            elif state == "in" and half and not b_half:
                kind, text = "ht", "Half-time: " + score
            elif b_state == "in" and state == "post":
                kind, text = "ft", "%s: %s" % (end_word, score)
            if kind:
                _events.append({"id": "%s-%d" % (gid, int(now)), "game": gid, "at": int(now), "kind": kind, "text": text,
                                "home": home, "away": away, "league": live[gid].get("league") or "",
                                "lp": live[gid].get("lp") or "", "teams": [live[gid].get("home") or "", live[gid].get("away") or ""]})
                new = True
                if log:
                    log("alerts: " + text)
    return new


def publish(log=None):
    """The last half hour's alerts to every active user."""
    from django.contrib.auth import get_user_model
    from django.db import close_old_connections
    from apps.accounts.models import UserAppData

    _cleared[0] = False
    now = time.time()
    _prune(now)
    value = {"v": 1, "at": int(now), "events": list(_events), "live": [dict(v, game=g) for g, v in _live.items()]}
    size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    close_old_connections()
    for user in get_user_model().objects.filter(is_active=True).only("id"):
        UserAppData.objects.update_or_create(user=user, key=KEY, defaults={"value": value, "byte_size": size})
    close_old_connections()


_cleared = [False]


def clear(log=None):
    """Score alerts switched off in the settings: what's kept is forgotten and every user's stored alerts emptied,
    once (then nothing more until they're switched on again)."""
    if _cleared[0]:
        return
    _prev.clear()
    _events.clear()
    _live.clear()
    _seen.clear()
    _down.clear()
    _back.clear()
    publish(log)
    _cleared[0] = True
