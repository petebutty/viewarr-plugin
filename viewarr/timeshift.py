"""Timeshift for Viewarr: pause, rewind and fast-forward live TV on any channel, from a buffer kept on the server.

While a TV watches a channel, a recorder (segmenter.py, its own process) copies that channel from Dispatcharr's own
proxy (which shares the one provider connection with everyone watching it, so the buffer costs no extra connection)
into a sliding HLS playlist of the last couple of hours, byte for byte as it arrives. The files sit under Dispatcharr's /data/logos folder, which its web server already serves
without a sign-in, in a folder named by a random token, so only a TV that was told the token can find it.

How a TV asks (Dispatcharr only lets admins run plugin actions, and every user must be able to pause, so the asking
goes through each user's own app data, which any signed-in user can write, watched here every second):

  TV writes   viewarr_timeshift_req  {"tvs": {"<tv id>": {"uuid": "<channel uuid>" or null, "at": <ms>}}}
              (each TV only changes its own entry; "at" changes every ~20 s while it watches: the keep-alive)
  plugin writes viewarr_timeshift    {"v": 1, "on": true, "window_s": 7200, "at": <s>,
                                      "buffers": {"<uuid>": {"url": "/logos/viewarr-ts/<token>/index.m3u8",
                                                             "started_at": <s>, "ready": true}},
                                      "refused": {"<uuid>": "<why>"}}

A buffer starts when any TV asks for its channel, is shared by every TV on that channel, and stops (the recorder ended,
folder deleted) as soon as no TV wants it: a TV that moved to another channel or stopped lets go at once, and one
that simply went quiet (switched off, lost its network) is let go after KEEPALIVE_S. Leftovers from a crash are
cleared when the service starts.
"""

import json
import os
import re
import secrets
import shutil
import signal
import threading
import time

REQ_KEY = "viewarr_timeshift_req"
REPLY_KEY = "viewarr_timeshift"
VERSION = 1

# Inside Dispatcharr's watched logos folder (its web server serves that folder at /logos/): the service sets the real
# place from Dispatcharr's own setting (use_logos) before any buffer runs.
ROOT = "/data/logos/viewarr-ts"
URL_BASE = "/logos/viewarr-ts"


def use_logos(path):
    """The watched logos folder as Dispatcharr has it configured."""
    global ROOT
    if path:
        ROOT = os.path.join(str(path), "viewarr-ts")


# Where the buffer files really live: always /data/timeshift, linked in at ROOT so Dispatcharr's web server serves
# them (the same idea as Dispatcharr's own /data/recordings). Left alone it's a folder inside Dispatcharr's data
# folder; to put it on another disk (a cache-only share, say) the admin maps that disk to /data/timeshift in Docker.
# Only this plugin's own buffer folders (BUF_NAME) are ever cleared there, so nothing else in it is touched.
BUF_DIR = "/data/timeshift"
BUF_NAME = re.compile(r"^[0-9a-f]{32}$")
# Before 0.6.8 the buffer could be kept in the recordings folder; whatever was left there is cleared once.
OLD_RECORDINGS_DIR = "/data/recordings/.viewarr-timeshift"
# Dispatcharr's own web server inside the container (uWSGI's HTTP port, which nginx hands /proxy/ to); overridable.
PROXY_BASE = os.environ.get("VIEWARR_TS_PROXY", "http://127.0.0.1:5656")
SEGMENTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "segmenter.py")


def _python():
    """The Python to run the recorder with: Dispatcharr's own (inside its web server sys.executable is the server)."""
    import sys
    for path in (os.path.join(sys.prefix, "bin", "python3"), shutil.which("python3") or "", sys.executable or ""):
        if path and os.path.basename(path).startswith("python") and os.path.exists(path):
            return path
    return "python3"


SEGMENT_S = 4
KEEPALIVE_S = 60
# (Three looks a second: a TV that has left a channel frees its buffer, and with it the provider's line, before the
# next channel is refused for want of one. 2026-11-26: with a recording on the other line, a change of channel
# failed on its first try and fell back to the backup provider.)
POLL_S = 0.3
SETTINGS_EVERY_S = 10
DEFAULT_WINDOW_MIN = 120
DEFAULT_MAX = 3
# Refused below this much free space (a 2-hour HD buffer is about 6 GB). The defaults of the settings
# "timeshift_min_free_gb" (this) and "timeshift_start_delay" (START_DELAY_S).
MIN_FREE_BYTES = 10 * 1024 ** 3
# While buffers run, free space is looked at every SPACE_EVERY_S; below half the free space kept the newest buffer is
# stopped (and that channel left alone for LOW_SPACE_REST_S), so a filling disk never fills up completely.
SPACE_EVERY_S = 60
LOW_SPACE_REST_S = 300
# buffer_space() writes a probe file: its answer is kept this long for the status.
SUGGEST_TTL_S = 3600
RESTARTS = 6
RESTART_WINDOW_S = 600
# After the recorder stops (the stream ended or went silent: Dispatcharr reconnecting, or moving the channel to another
# stream), the next start waits: 2 s, then twice as long each time (at most 5 min), and only with the channel playing.
# A recorder that then ran STEADY_S counts as recovered: the waits start again from 2 s. Given up (RESTARTS short runs
# in RESTART_WINDOW_S): that channel is left alone GIVE_UP_S. (2026-11-25: restarts every few seconds against a
# channel whose stream was failing each held one of Dispatcharr's web workers, until none was left: no live TV, no
# app. 2026-12-22: the first wait was 20 s, a 20 s hole in the buffer for every hiccup of the stream.)
RESTART_BACKOFF_S = 2
RESTART_BACKOFF_MAX_S = 300
STEADY_S = 60
REJOIN_WAIT_S = 10
GIVE_UP_S = 900
# A channel's buffer starts only once it has been playing this long: connecting in its first seconds, while the TV's
# own player is still filling up, made the picture stutter at the start (2026-11-25).
START_DELAY_S = 15


def setting_number(value, default, lo, hi):
    """A number setting (a select's text, a typed number), kept between lo and hi; default when it isn't one."""
    try:
        return max(lo, min(int(float(str(value).strip())), hi))
    except (TypeError, ValueError):
        return default


def channel_playing(uuid):
    """Whether Dispatcharr has the channel running (its stream state "active"), read from its own Redis. The buffer
    only connects to a channel that's playing: connecting while it's starting or failing waits inside Dispatcharr's
    web worker. Unknown (Redis unreadable): not playing."""
    try:
        from core.utils import RedisClient
        r = RedisClient.get_client()
        state = r.hget("live:channel:%s:metadata" % uuid, "state")
        if isinstance(state, bytes):
            state = state.decode("utf-8", "replace")
        return state == "active"
    except Exception:
        return False
ENTRY_TTL_S = 600

# A channel uuid, or the handle of a stream a TV plays directly (Dispatcharr's preview hash).
_UUID = re.compile(r"^[A-Za-z0-9_-]{8,80}$")


def _popen():
    """Popen for the recorder. The subprocess module as Dispatcharr has it (gevent's, once it's patched in): it starts
    processes from the service's thread. gevent's saved copy of the standard library's Popen (0.6.6 used it) can't
    fork under gevent: every start failed with "'NoneType' object is not callable" (2026-11-25), and timeshift never
    started on any channel. That copy only when the module's own is somehow missing."""
    import subprocess
    if callable(getattr(subprocess, "Popen", None)):
        return subprocess.Popen
    try:
        from gevent import monkey
        original = monkey.get_original("subprocess", "Popen")
        if callable(original):
            return original
    except Exception:
        pass
    raise RuntimeError("no way to start the recorder here")


def settings_of(settings):
    s = settings or {}
    on = s.get("timeshift", True) is not False
    try:
        window = int(str(s.get("timeshift_window") or DEFAULT_WINDOW_MIN).strip())
    except ValueError:
        window = DEFAULT_WINDOW_MIN
    try:
        most = int(str(s.get("timeshift_max") or DEFAULT_MAX).strip())
    except ValueError:
        most = DEFAULT_MAX
    return on, max(10, min(window, 480)) * 60, max(1, min(most, 10))


def _place_info(path):
    """(writable, free bytes, device id) for a place, or None when it can't be used."""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".viewarr-write-test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        st = os.statvfs(path)
        return (True, st.f_bavail * st.f_frsize, os.stat(path).st_dev)
    except OSError:
        return None


_space = {"at": 0.0, "value": None}


def buffer_space(fresh=False):
    """(free GB in /data/timeshift or None, whether it's its own mapped disk). Kept for SPACE_TTL_S unless [fresh]."""
    if not fresh and _space["value"] is not None and time.time() - _space["at"] < SUGGEST_TTL_S:
        return _space["value"]
    info = _place_info(BUF_DIR)
    try:
        mapped = os.path.ismount(BUF_DIR)
    except OSError:
        mapped = False
    value = (round(info[1] / 1e9) if info else None, mapped)
    _space.update(at=time.time(), value=value)
    return value


def _clear_old_recordings_dir(log=None):
    """Removes the buffer folder older versions could keep in the recordings folder (only this plugin's own hidden
    folder; nothing else in recordings is touched)."""
    try:
        if os.path.isdir(OLD_RECORDINGS_DIR) and not os.path.islink(OLD_RECORDINGS_DIR):
            shutil.rmtree(OLD_RECORDINGS_DIR, ignore_errors=True)
            if log:
                log("timeshift: removed the old buffer folder %s" % OLD_RECORDINGS_DIR)
    except OSError:
        pass


def link_buffer_dir(log=None):
    """Makes ROOT a link to /data/timeshift (once, at start, before any buffer runs). Older versions kept the buffer
    in ROOT itself or behind a link elsewhere; that's replaced, and their leftovers cleared."""
    try:
        os.makedirs(BUF_DIR, exist_ok=True)
        if os.path.islink(ROOT):
            old = os.readlink(ROOT)
            if old == BUF_DIR:
                return True
            os.unlink(ROOT)
            if old.startswith(BUF_DIR + "/") and os.path.basename(old) == "viewarr-timeshift":
                shutil.rmtree(old, ignore_errors=True)  # 0.6.8 test builds: a folder inside /data/timeshift
        elif os.path.isdir(ROOT):
            shutil.rmtree(ROOT, ignore_errors=True)
        os.symlink(BUF_DIR, ROOT)
        if log:
            log("timeshift: buffer folder is %s" % BUF_DIR)
        return True
    except OSError as e:
        if log:
            log("timeshift: buffer folder %s couldn't be used (%s)" % (BUF_DIR, e))
        return False


class Buffer:
    def __init__(self, uuid, window_s):
        self.uuid = uuid
        self.token = secrets.token_hex(16)
        self.dir = os.path.join(ROOT, self.token)
        self.window_s = window_s
        self.started_at = int(time.time())
        self.proc = None
        self.ready = False
        self.restarts = []
        self.next_start = 0.0
        self.spawned_at = 0.0
        self.log_path = None

    @property
    def url(self):
        return "%s/%s/index.m3u8" % (URL_BASE, self.token)

    def command(self):
        # (An earlier run's playlist in the folder is carried on, after a break mark: segmenter.py.)
        return [_python(), SEGMENTER, "%s/proxy/ts/stream/%s?output_format=mpegts" % (PROXY_BASE, self.uuid), self.dir, str(self.window_s)]

    def spawn(self, log_dir):
        os.makedirs(self.dir, exist_ok=True)
        os.makedirs(log_dir, exist_ok=True)
        self.log_path = os.path.join(log_dir, "ts_%s.log" % self.token)
        err = open(self.log_path, "ab")
        try:
            self.spawned_at = time.time()
            self.proc = _popen()(self.command(), stdin=open(os.devnull, "rb"), stdout=open(os.devnull, "wb"),
                                 stderr=err, close_fds=True, start_new_session=True)
        finally:
            err.close()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def segments(self):
        try:
            with open(os.path.join(self.dir, "index.m3u8"), encoding="utf-8", errors="replace") as f:
                return f.read().count("#EXTINF")
        except OSError:
            return 0

    def last_error(self):
        try:
            with open(self.log_path, "rb") as f:
                f.seek(max(0, os.path.getsize(self.log_path) - 300))
                lines = f.read().decode("utf-8", "replace").strip().splitlines()
            return lines[-1][:160] if lines else ""
        except Exception:
            return ""

    def kill(self):
        # Stopped at once (SIGKILL), not asked to finish: its folder is deleted straight after, so there's nothing to
        # finish writing, and asking took up to 2 s while the recorder kept the channel's stream open on the old channel.
        # (2026-12-08: the buffer should let go the moment the TV changes channel.)
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                p.kill()
                for _ in range(10):
                    if p.poll() is not None:
                        break
                    time.sleep(0.1)
            except Exception:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)
        if self.log_path:
            try:
                os.remove(self.log_path)
            except OSError:
                pass


def sweep(log=None, log_dir=None):
    """Leftovers from an earlier run (a crash or a restart of Dispatcharr): stray recorders, their folders and
    their logs (ts_*.log in [log_dir])."""
    killed = 0
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) == os.getpid():
                continue
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f:
                    cmd = f.read()
            except OSError:
                continue
            if (b"ffmpeg" in cmd or b"segmenter.py" in cmd) and b"/viewarr-ts/" in cmd:
                try:
                    os.kill(int(pid), signal.SIGKILL)
                    killed += 1
                except OSError:
                    pass
    except OSError:
        pass
    left = 0
    for place in (ROOT, BUF_DIR):
        if not os.path.isdir(place):
            continue
        for name in os.listdir(place):
            # Only the plugin's own buffer folders: anything else someone keeps in a mapped disk stays.
            if BUF_NAME.match(name) and os.path.isdir(os.path.join(place, name)):
                shutil.rmtree(os.path.join(place, name), ignore_errors=True)
                left += 1
    logs = 0
    if log_dir and os.path.isdir(log_dir):
        for name in os.listdir(log_dir):
            if name.startswith("ts_") and name.endswith(".log"):
                try:
                    os.remove(os.path.join(log_dir, name))
                    logs += 1
                except OSError:
                    pass
    if log and (killed or left or logs):
        log("timeshift: cleared %d leftover buffer folder(s), %d stray recorder(s), %d old log(s)" % (left, killed, logs))


class Manager:
    def __init__(self, data_dir, settings_fn, log=None):
        self.data_dir = data_dir
        self.log_dir = os.path.join(data_dir, "timeshift")
        self.settings_fn = settings_fn
        self.failed_until = {}
        # When each wanted channel was first seen playing (for START_DELAY_S).
        self.playing_since = {}
        self.log = log or (lambda m: None)
        self.buffers = {}
        self.refused = {}
        self.seen = {}  # (user id, tv id) → (its last "at", server time we saw it change, uuid)
        self.on, self.window_s, self.most = True, DEFAULT_WINDOW_MIN * 60, DEFAULT_MAX
        self.settings_at = 0.0
        self.published = {}  # user id → the reply last written to them
        self.space_at = 0.0

    # ---- the loop

    def run(self, stop):
        sweep(self.log, self.log_dir)
        try:
            while not stop.is_set():
                try:
                    self.round()
                except Exception as exc:
                    self.log("timeshift: round failed: %s" % exc)
                    stop.wait(5)
                stop.wait(POLL_S)
        finally:
            for b in list(self.buffers.values()):
                b.kill()
            self.buffers.clear()

    def _settings(self):
        if time.time() - self.settings_at < SETTINGS_EVERY_S:
            return
        self.settings_at = time.time()
        try:
            raw = self.settings_fn() or {}
            self.on, self.window_s, self.most = settings_of(raw)
            # "all" channels, or only those without the provider's catch-up (the TVs skip asking for those).
            self.channels = "no_catchup" if str(raw.get("timeshift_channels") or "all").strip() == "no_catchup" else "all"
            # (Settings since 0.6.16: the start delay, and the free space kept on the buffer's disk; a running
            # buffer is stopped at half of it.)
            self.start_delay = setting_number(raw.get("timeshift_start_delay"), START_DELAY_S, 0, 120)
            self.min_free = setting_number(raw.get("timeshift_min_free_gb"), MIN_FREE_BYTES // 1024 ** 3, 2, 500) * 1024 ** 3
            if not getattr(self, "placed", False):
                log = getattr(self, "log", None)
                _clear_old_recordings_dir(log)
                self.placed = link_buffer_dir(log)
        except Exception:
            pass

    def round(self):
        from django.db import close_old_connections
        from apps.accounts.models import UserAppData

        self._settings()
        now = time.time()
        close_old_connections()
        rows = list(UserAppData.objects.filter(key=REQ_KEY).values_list("user_id", "value", "updated_at"))
        wanted = {}  # uuid → user ids watching it
        users = set()
        live_keys = set()
        for user_id, value, updated in rows:
            tvs = (value or {}).get("tvs") if isinstance(value, dict) else None
            if not isinstance(tvs, dict):
                continue
            for tv, entry in tvs.items():
                if not isinstance(entry, dict):
                    continue
                key = (user_id, str(tv)[:40])
                at, uuid = entry.get("at"), entry.get("uuid")
                uuid = str(uuid) if uuid and _UUID.match(str(uuid)) else None
                old = self.seen.get(key)
                if old is None:
                    # First sight (e.g. after a restart): as fresh as the row itself, so a TV switched off long ago
                    # doesn't start a buffer.
                    self.seen[key] = (at, updated.timestamp() if updated else 0, uuid)
                elif old[0] != at or old[2] != uuid:
                    # A keep-alive or a change of channel: counted from now, by the server's clock (a TV whose own
                    # clock is wrong still works).
                    self.seen[key] = (at, now, uuid)
                live_keys.add(key)
                _, seen_at, seen_uuid = self.seen[key]
                if seen_uuid and now - seen_at <= KEEPALIVE_S:
                    wanted.setdefault(seen_uuid, set()).add(user_id)
                    users.add(user_id)
        for key in list(self.seen):
            if key not in live_keys or now - self.seen[key][1] > ENTRY_TTL_S:
                self.seen.pop(key, None)

        if not self.on:
            wanted = {}
        changed = False
        # (Failed starts whose wait is over are forgotten.)
        for uuid in [u for u, t in self.failed_until.items() if t <= now]:
            self.failed_until.pop(uuid, None)
        changed = self._check_space(now) or changed
        # Let go of what nobody wants any more.
        for uuid in [u for u in self.buffers if u not in wanted]:
            b = self.buffers.pop(uuid)
            b.kill()
            self.log("timeshift: stopped %s after %d min" % (uuid, (now - b.started_at) // 60))
            changed = True
        # Start what's newly wanted (up to the limit), keep the rest running.
        for uuid in sorted(wanted, key=lambda u: u not in self.buffers):
            b = self.buffers.get(uuid)
            if b is None:
                # (After a failed start, that channel waits a minute before trying again: no start every second.)
                if time.time() < self.failed_until.get(uuid, 0):
                    continue
                # (Only once Dispatcharr has had the channel playing for the TV a while: see channel_playing and
                # START_DELAY_S.)
                if not channel_playing(uuid):
                    self.playing_since.pop(uuid, None)
                    continue
                since = self.playing_since.setdefault(uuid, now)
                if now - since < getattr(self, "start_delay", START_DELAY_S):
                    continue
                why = self._refuse_reason()
                if why:
                    if self.refused.get(uuid) != why:
                        self.refused[uuid] = why
                        self.log("timeshift: refused %s (%s)" % (uuid, why))
                        changed = True
                    continue
                b = Buffer(uuid, self.window_s)
                try:
                    b.spawn(self.log_dir)
                except Exception as exc:
                    self.failed_until[uuid] = time.time() + 60
                    self.refused[uuid] = "the recorder didn't start"
                    self.log("timeshift: couldn't start the recorder for %s: %s" % (uuid, exc))
                    b.kill()
                    changed = True
                    continue
                self.buffers[uuid] = b
                self.refused.pop(uuid, None)
                self.log("timeshift: started %s (window %d min, for %d user(s))" % (uuid, self.window_s // 60, len(wanted[uuid])))
                changed = True
                continue
            if not b.alive():
                if b.next_start == 0.0 and b.spawned_at and now - b.spawned_at >= STEADY_S:
                    b.restarts = []
                b.restarts = [t for t in b.restarts if now - t < RESTART_WINDOW_S]
                if len(b.restarts) >= RESTARTS:
                    self.log("timeshift: %s keeps stopping (%s); given up for %d min" % (uuid, b.last_error() or "no message", GIVE_UP_S // 60))
                    self.buffers.pop(uuid).kill()
                    self.refused[uuid] = "the stream keeps stopping"
                    # (Left alone a while: it was started afresh the next round, and gave up again, without end.)
                    self.failed_until[uuid] = now + GIVE_UP_S
                    changed = True
                    continue
                # Not straight away: after a wait that doubles each time, and only with the channel playing again.
                if b.next_start == 0.0:
                    wait = min(RESTART_BACKOFF_S * (2 ** len(b.restarts)), RESTART_BACKOFF_MAX_S)
                    b.next_start = now + wait
                    self.log("timeshift: %s stopped (%s); trying again in %d s" % (uuid, b.last_error() or "no message", wait))
                if now < b.next_start:
                    continue
                # (With the channel playing again: a TV on live TV starts it again by itself within seconds. Not
                # playing after REJOIN_WAIT_S more and still asked for: the TV is paused or watching from the buffer,
                # so nobody else will start it, and the recorder does. It was left waiting for good, and the buffer
                # ended where the stream had dropped.)
                if not channel_playing(uuid) and now < b.next_start + REJOIN_WAIT_S:
                    continue
                b.next_start = 0.0
                b.restarts.append(now)
                try:
                    b.spawn(self.log_dir)
                except Exception:
                    pass
            if not b.ready and b.segments() >= 2:
                b.ready = True
                changed = True
        for uuid in [u for u in self.playing_since if u not in wanted or u in self.buffers]:
            self.playing_since.pop(uuid, None)
        # Refusals are forgotten once nobody asks for that channel.
        for uuid in [u for u in self.refused if u not in wanted]:
            self.refused.pop(uuid)
            changed = True
        self._publish(users, changed)

    def _check_space(self, now):
        """Every SPACE_EVERY_S while buffers run: below half the free space kept, the newest buffer is stopped (refused
        "low disk space", that channel left alone LOW_SPACE_REST_S). True when one was stopped."""
        if not self.buffers or now - self.space_at < SPACE_EVERY_S:
            return False
        self.space_at = now
        try:
            st = os.statvfs(ROOT)
            free = st.f_bavail * st.f_frsize
        except OSError:
            return False
        if free >= getattr(self, "min_free", MIN_FREE_BYTES) // 2:
            return False
        uuid = max(self.buffers, key=lambda u: self.buffers[u].started_at)
        self.buffers.pop(uuid).kill()
        self.refused[uuid] = "low disk space"
        self.failed_until[uuid] = now + LOW_SPACE_REST_S
        self.log("timeshift: stopped %s: low disk space (%.1f GB free in the buffer folder)" % (uuid, free / 1e9))
        return True

    def _refuse_reason(self):
        if len(self.buffers) >= self.most:
            return "%d channels are already buffered" % self.most
        try:
            os.makedirs(ROOT, exist_ok=True)
            st = os.statvfs(ROOT)
            if st.f_bavail * st.f_frsize < getattr(self, "min_free", MIN_FREE_BYTES):
                return "not enough free space"
        except OSError:
            return "the buffer folder can't be made"
        return None

    def reply(self):
        return {
            "v": VERSION, "on": self.on, "window_s": self.window_s, "segment_s": SEGMENT_S,
            "channels": getattr(self, "channels", "all"),
            "buffers": {u: {"url": b.url, "started_at": b.started_at, "ready": b.ready} for u, b in self.buffers.items()},
            "refused": dict(self.refused),
        }

    def _publish(self, users, changed):
        """The state to each user with a TV asking (and a last copy to one that just stopped). Written only when it
        changed, or every 30 s as a sign of life."""
        from django.contrib.auth import get_user_model
        from apps.accounts.models import UserAppData

        body = self.reply()
        now = time.time()
        targets = set(users) | set(self.published)
        for user_id in targets:
            last = self.published.get(user_id)
            if last is not None and last[0] == body and now - last[1] < 30:
                continue
            value = dict(body, at=int(now))
            size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            try:
                user = get_user_model().objects.filter(id=user_id).only("id").first()
                if user is None:
                    self.published.pop(user_id, None)
                    continue
                UserAppData.objects.update_or_create(user=user, key=REPLY_KEY, defaults={"value": value, "byte_size": size})
            except Exception as exc:
                self.log("timeshift: couldn't write to user %s: %s" % (user_id, exc))
                continue
            if user_id in users:
                self.published[user_id] = (body, now)
            else:
                self.published.pop(user_id, None)  # its last copy written: nothing more until it asks again


_thread = None
_manager = None


def start(stop, data_dir, settings_fn, log=None):
    """The timeshift thread, once per service; it ends (stopping every buffer) when the service's stop event is set."""
    global _thread, _manager
    if _thread is not None and _thread.is_alive():
        return _thread
    _manager = Manager(data_dir, settings_fn, log)
    _thread = threading.Thread(target=_manager.run, args=(stop,), name="viewarr-timeshift", daemon=True)
    _thread.start()
    return _thread


def status():
    m = _manager
    if m is None:
        return {"on": None, "buffers": 0}
    free, mapped = buffer_space()
    need = round(m.window_s / 3600 * 3 * m.most)  # about 3 GB an hour per HD channel
    return {"on": m.on, "window_min": m.window_s // 60, "buffers": len(m.buffers),
            "channels": sorted(m.buffers), "refused": dict(m.refused),
            "folder": BUF_DIR, "mapped": mapped, "free_gb": free, "need_gb": need}
