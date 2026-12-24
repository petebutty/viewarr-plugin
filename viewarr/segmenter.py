"""The timeshift recorder: one channel's live stream, kept exactly as it arrives, cut into a sliding HLS playlist.

Run as its own process by timeshift.py (never inside Dispatcharr's web workers):

    python3 segmenter.py <stream url> <folder> <window seconds>

Why not ffmpeg (0.6.5 to 0.6.17 used it): ffmpeg re-times the stream by its own timestamps and cuts by them. A
provider's stream is not that tidy. When Dispatcharr reconnects or moves the channel to another stream the timestamps
start somewhere else; a struggling stream loses packets or its clock runs fast. ffmpeg then listed one segment as ten
hours long, stopped cutting altogether, or died with the connection, and the playlist's clock ran away from the real
one, so "carry on from where I paused" landed minutes off (2026-12-22).

What this does instead, as the recorders that hold up do:
  * the bytes are stored untouched (188-byte MPEG-TS packets): what plays back is exactly what played live;
  * segments are cut on a picture that can start one (a keyframe), about every SEGMENT_S of the stream's own time, and
    by the real clock when the stream's time can't be trusted, so cutting never waits on a timestamp;
  * every segment starts with the stream's tables (PAT and PMT), so a player can start on any of them;
  * every segment carries the real time it was live (the line "#EXT-X-VIEWARR-LIVE:<ms>", which players pass
    over and Viewarr reads). EXT-X-PROGRAM-DATE-TIME stays the playlist's own unbroken clock (the first segment's
    start plus the lengths before), which is what a player's timeline is built from: the two differ as soon as the
    stream has had a gap or its clock ran fast, and a player given the real times there would shift its place;
  * a break in the stream (its clock jumping, a reconnect, a restart of this recorder) is written as
    EXT-X-DISCONTINUITY: the player starts its timing afresh there and plays on;
  * no listed length is ever above the playlist's fixed target, whatever the stream says.

It ends (exit 2) when the stream ends or nothing arrives for STALL_S; timeshift.py starts it again when the channel
is playing, and it carries on in the same playlist after a break mark.
"""

import http.client
import os
import re
import sys
import time
from urllib.parse import urlsplit

SEGMENT_S = 4.0
# A segment is cut by now even without a keyframe (a stream that marks none, or very long gaps between them).
MAX_SEGMENT_S = 8.0
# The playlist's fixed target: no listed length goes above it.
TARGET_S = 10
STALL_S = 15.0
# The real time of a run is settled over this long (see Recorder.live_time).
ANCHOR_S = 20.0
# The stream's clock (PCR) moving more than this between two readings, or backwards: a break.
PCR_STEP_MAX = 90000
PCR_WRAP = 1 << 33
# Segments that left the playlist stay on disk this long (a player may still be fetching one).
DELETE_AFTER_S = 60.0
USER_AGENT = "Viewarr-Timeshift"
PKT = 188
VIDEO_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x33}


def keyframe(pkt, stream_type):
    """Whether this video packet (the start of a picture) starts a keyframe: the stream's own flag, else the first
    bytes of the picture (H.264: a sequence header or an IDR slice; HEVC: a parameter set or an IRAP slice; MPEG-2: a
    sequence header)."""
    afc = (pkt[3] >> 4) & 3
    at = 4
    if afc & 2:
        alen = pkt[4]
        if alen and pkt[5] & 0x40:
            return True
        at = 5 + alen
    if not afc & 1 or at >= PKT - 4:
        return False
    pay = pkt[at:]
    i = pay.find(b"\x00\x00\x01", 9)  # past the PES header's own start code
    while 0 <= i < len(pay) - 4:
        b = pay[i + 3]
        if stream_type == 0x1B:
            if b & 0x1F in (5, 7):
                return True
        elif stream_type == 0x24:
            if 16 <= (b >> 1) & 0x3F <= 21 or 32 <= (b >> 1) & 0x3F <= 34:
                return True
        elif b == 0xB3:
            return True
        i = pay.find(b"\x00\x00\x01", i + 3)
    return False


class Tables:
    """The stream's PAT and PMT as they last arrived (the packets themselves, to start every segment with), and what
    they say: which packets carry the clock and the picture."""

    def __init__(self):
        self.pat = b""
        self.pmt = b""
        self.pmt_pid = None
        self.pcr_pid = None
        self.video_pid = None
        self.video_type = 0
        self._pmt_parts = []
        self._pmt_need = 0

    @staticmethod
    def _payload(pkt):
        afc = (pkt[3] >> 4) & 3
        if not afc & 1:
            return b""
        at = 4 + (1 + pkt[4] if afc & 2 else 0)
        return pkt[at:] if at < PKT else b""

    def see_pat(self, pkt):
        if not pkt[1] & 0x40:
            return
        pay = self._payload(pkt)
        if len(pay) < 13:
            return
        sec = pay[1 + pay[0]:]
        if len(sec) < 12 or sec[0] != 0x00:
            return
        end = min(len(sec), 3 + (((sec[1] & 0x0F) << 8) | sec[2]) - 4)
        for i in range(8, end - 3, 4):
            if (sec[i] << 8) | sec[i + 1]:
                pid = ((sec[i + 2] & 0x1F) << 8) | sec[i + 3]
                if pid != self.pmt_pid:
                    self.pmt_pid, self.pmt, self.pcr_pid, self.video_pid = pid, b"", None, None
                self.pat = bytes(pkt)
                return

    def see_pmt(self, pkt):
        pay = self._payload(pkt)
        if pkt[1] & 0x40:
            if len(pay) < 4:
                return
            sec = pay[1 + pay[0]:]
            if len(sec) < 3 or sec[0] != 0x02:
                self._pmt_parts = []
                return
            self._pmt_need = 3 + (((sec[1] & 0x0F) << 8) | sec[2])
            self._pmt_parts = [(bytes(pkt), sec)]
        elif self._pmt_parts:
            self._pmt_parts.append((bytes(pkt), pay))
        else:
            return
        sec = b"".join(p[1] for p in self._pmt_parts)
        if len(sec) < self._pmt_need:
            if len(self._pmt_parts) > 8:
                self._pmt_parts = []
            return
        sec = sec[:self._pmt_need]
        packets = b"".join(p[0] for p in self._pmt_parts)
        self._pmt_parts = []
        if len(sec) < 16:
            return
        self.pcr_pid = ((sec[8] & 0x1F) << 8) | sec[9]
        i = 12 + (((sec[10] & 0x0F) << 8) | sec[11])
        video = None
        while i + 5 <= len(sec) - 4:
            stype = sec[i]
            pid = ((sec[i + 1] & 0x1F) << 8) | sec[i + 2]
            if video is None and stype in VIDEO_TYPES:
                video = (pid, stype)
            i += 5 + (((sec[i + 3] & 0x0F) << 8) | sec[i + 4])
        self.video_pid, self.video_type = video if video else (None, 0)
        self.pmt = packets

    def head(self):
        return self.pat + self.pmt


class Playlist:
    """The sliding playlist and its files. Entries: [file name, length ms, real time ms, starts a new run].
    [clock_ms]: the playlist's own time of its first entry (it only ever moves on by the lengths that left)."""

    LINE = re.compile(r"^seg_(\d{6})\.ts$")

    def __init__(self, folder, window_s):
        self.folder = folder
        self.window_s = window_s
        self.path = os.path.join(folder, "index.m3u8")
        self.entries = []
        self.sequence = 0
        self.disc_sequence = 0
        self.next_index = 0
        self.clock_ms = 0
        self.removed = []  # (file name, when it left the playlist)
        self._load()

    def _load(self):
        """An earlier run's playlist (this recorder started again): carried on."""
        try:
            with open(self.path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            return
        disc, when, dur, live, clock = False, 0, 0, 0, None
        for line in lines:
            if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                self.sequence = int(line.split(":", 1)[1] or 0)
            elif line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
                self.disc_sequence = int(line.split(":", 1)[1] or 0)
            elif line == "#EXT-X-DISCONTINUITY":
                disc = True
            elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
                when = parse_time(line.split(":", 1)[1])
            elif line.startswith("#EXT-X-VIEWARR-LIVE:"):
                try:
                    live = int(line.split(":", 1)[1])
                except ValueError:
                    live = 0
            elif line.startswith("#EXTINF:"):
                try:
                    dur = int(round(float(line.split(":", 1)[1].split(",")[0]) * 1000))
                except ValueError:
                    dur = 0
            elif self.LINE.match(line):
                if os.path.exists(os.path.join(self.folder, line)):
                    if not self.entries:
                        self.clock_ms = when
                    self.entries.append([line, dur, live or when, disc and bool(self.entries)])
                    self.next_index = int(self.LINE.match(line).group(1)) + 1
                else:
                    # A file that's gone: what was listed before it is gone with it.
                    self.sequence += len(self.entries) + 1
                    self.disc_sequence += sum(1 for e in self.entries if e[3]) + (1 if disc and self.entries else 0)
                    self.entries = []
                disc, live = False, 0
        # Files an earlier run no longer lists (it stopped before deleting them), and half-written ones.
        listed = set(e[0] for e in self.entries)
        try:
            for name in os.listdir(self.folder):
                m = self.LINE.match(name)
                if (m and name not in listed) or name.endswith(".ts.tmp"):
                    self.next_index = max(self.next_index, int(m.group(1)) + 1) if m else self.next_index
                    os.remove(os.path.join(self.folder, name))
        except OSError:
            pass

    def new_name(self):
        name = "seg_%06d.ts" % self.next_index
        self.next_index += 1
        return name

    def add(self, name, dur_s, live_ms, disc):
        if not self.entries:
            self.clock_ms = max(self.clock_ms, live_ms)
        entry = [name, max(1, int(round(dur_s * 1000))), live_ms, disc and bool(self.entries)]
        self.entries.append(entry)
        now = time.time()
        while len(self.entries) > 3 and sum(e[1] for e in self.entries) - self.entries[0][1] >= self.window_s * 1000:
            gone = self.entries.pop(0)
            self.sequence += 1
            self.clock_ms += gone[1]
            self.removed.append((gone[0], now))
            # The new first segment's break mark isn't written (nothing is listed before it): counted instead.
            if self.entries[0][3]:
                self.entries[0][3] = False
                self.disc_sequence += 1
        self.write()
        while self.removed and now - self.removed[0][1] >= DELETE_AFTER_S:
            try:
                os.remove(os.path.join(self.folder, self.removed.pop(0)[0]))
            except OSError:
                pass
        return entry

    def write(self):
        out = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:%d" % TARGET_S,
               "#EXT-X-MEDIA-SEQUENCE:%d" % self.sequence, "#EXT-X-DISCONTINUITY-SEQUENCE:%d" % self.disc_sequence]
        clock = self.clock_ms
        for name, dur, live, disc in self.entries:
            if disc:
                out.append("#EXT-X-DISCONTINUITY")
            out.append("#EXT-X-PROGRAM-DATE-TIME:" + format_time(clock))
            out.append("#EXT-X-VIEWARR-LIVE:%d" % live)
            out.append("#EXTINF:%.3f," % (dur / 1000.0))
            out.append(name)
            clock += dur
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        os.replace(tmp, self.path)


def format_time(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + ".%03dZ" % (ms % 1000)


def parse_time(text):
    m = re.match(r"\s*(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,3}))?", text)
    if not m:
        return 0
    import calendar
    whole = calendar.timegm(tuple(int(x) for x in m.groups()[:6]) + (0, 0, 0))
    return whole * 1000 + int((m.group(7) or "0").ljust(3, "0"))


class Recorder:
    def __init__(self, folder, window_s):
        self.folder = folder
        self.list = Playlist(folder, window_s)
        self.tables = Tables()
        self.file = None
        self.name = None
        self.tmp = None
        # The first segment of this run of the recorder follows whatever an earlier run left: a break.
        self.disc_next = True
        self.seg_bytes = 0
        self.seg_wall = 0.0        # when its first byte arrived
        self.seg_pcr = None        # the stream's clock at its start
        self.seg_live_ms = 0       # the real time it was live
        self.last_pcr = None
        self.run_pcr0 = None       # the clock at the start of this run (between breaks)
        self.anchor_old = None     # ... over the ANCHOR_S before
        self.anchor_new = None     # ... over the ANCHOR_S now
        self.anchor_at = 0.0
        self.last_live_ms = 0
        self.recent = []           # this run's newest segments: [listed entry, seconds into the run, when it opened]
        self.has_key = False       # this segment started on a keyframe
        self.seen_key = False

    # ---- time

    def media_s(self):
        """How long this segment is by the stream's own clock, or None when it has none to go by."""
        if self.seg_pcr is None or self.last_pcr is None:
            return None
        d = ((self.last_pcr - self.seg_pcr) % PCR_WRAP) / 90000.0
        return d if d < 3600 else None

    def live_time(self, now, pcr):
        """The real time the picture at [pcr] was live, in ms: when it arrived, less the wait of a lump. Dispatcharr
        hands the stream on in lumps (a second or more of it at once, and a new connection its last few seconds
        together): the last picture of a lump is live as it arrives, the ones before it were live that much earlier.
        So each picture's arrival is compared with how far into the run it is, and the smallest difference lately is
        where the run really sits on the clock. A stream whose clock runs slow or fast, or that stood still a while,
        moves that difference: only the last 2 x ANCHOR_S count, and never more than 30 s is taken off."""
        if pcr is None or self.run_pcr0 is None:
            return int(now * 1000)
        m = ((pcr - self.run_pcr0) % PCR_WRAP) / 90000.0
        d = now - m
        if self.anchor_new is None or now - self.anchor_at >= ANCHOR_S:
            self.anchor_old, self.anchor_new, self.anchor_at = self.anchor_new, d, now
        elif d < self.anchor_new:
            self.anchor_new = d
        anchor = self.anchor_new if self.anchor_old is None else min(self.anchor_old, self.anchor_new)
        return int(max(now - 30.0, min(now, anchor + m)) * 1000)

    # ---- segments

    def open(self, now, pcr):
        self.name = self.list.new_name()
        self.tmp = os.path.join(self.folder, self.name + ".tmp")
        self.file = open(self.tmp, "wb")
        head = self.tables.head()
        self.file.write(head)
        self.seg_bytes = 0
        self.seg_wall = now
        self.seg_pcr = pcr
        live = self.live_time(now, pcr)
        self.seg_live_ms = max(live, self.last_live_ms + 1)

    def close(self, now):
        if self.file is None:
            return
        self.file.close()
        self.file = None
        wall = max(0.0, now - self.seg_wall)
        media = self.media_s()
        # By the stream's clock when it's believable, else by the real one; never above the playlist's target.
        dur = media if media is not None and 0.05 <= media <= TARGET_S - 0.5 else wall
        dur = max(0.05, min(dur, TARGET_S - 0.5))
        if self.seg_bytes < PKT * 8:
            try:
                os.remove(self.tmp)
            except OSError:
                pass
            return
        os.replace(self.tmp, os.path.join(self.folder, self.name))
        entry = self.list.add(self.name, dur, self.seg_live_ms, self.disc_next)
        # (In order, but never pushed on by the lengths: a stream whose clock runs fast lists more than really passed.)
        self.last_live_ms = self.seg_live_ms
        self.disc_next = False
        if self.seg_pcr is not None and self.run_pcr0 is not None:
            self.recent.append([entry, ((self.seg_pcr - self.run_pcr0) % PCR_WRAP) / 90000.0, self.seg_wall])
            self.settle(now)

    def settle(self, now):
        """A run's first segments are stamped before the run's place on the clock is known (a new connection gets
        its last few seconds in one lump, so they all "arrive" together): put right here, each time one closes,
        from where the run is now known to sit. Only the last ANCHOR_S of segments; never later than they arrived."""
        if self.anchor_new is None:
            return
        anchor = self.anchor_new if self.anchor_old is None else min(self.anchor_old, self.anchor_new)
        self.recent = [r for r in self.recent if now - r[2] < ANCHOR_S and r[0] in self.list.entries]
        if not self.recent:
            return
        at = self.list.entries.index(self.recent[0][0])
        before = self.list.entries[at - 1][2] if at > 0 else 0
        changed = False
        for entry, m, wall in self.recent:
            live = max(int(max(wall - 30.0, min(wall, anchor + m)) * 1000), before + 1)
            if live != entry[2]:
                entry[2] = live
                changed = True
            before = live
        self.last_live_ms = before
        if changed:
            self.list.write()

    def cut(self, now, pcr, disc=False):
        self.close(now)
        if disc:
            self.disc_next = True
            self.run_pcr0, self.anchor_old, self.anchor_new = pcr, None, None
            self.recent = []
        self.open(now, pcr)

    def break_here(self, now):
        """The stream broke off (its clock jumped, a silence): what's written so far is one segment, and the next
        starts a new run."""
        self.close(now)
        self.disc_next = True
        self.last_pcr = None
        self.seg_pcr = None
        self.run_pcr0, self.anchor_old, self.anchor_new = None, None, None
        self.recent = []

    # ---- the stream

    def feed(self, data, now):
        """Whole packets, in order. Returns nothing; writes segments as they complete."""
        t = self.tables
        start = 0
        n = len(data)
        for i in range(0, n, PKT):
            b1 = data[i + 1]
            pid = ((b1 & 0x1F) << 8) | data[i + 2]
            if pid == 0:
                t.see_pat(data[i:i + PKT])
                continue
            if pid == t.pmt_pid:
                t.see_pmt(data[i:i + PKT])
                continue
            if pid != t.pcr_pid and pid != t.video_pid:
                continue
            b3 = data[i + 3]
            if pid == t.pcr_pid and b3 & 0x20 and data[i + 4] >= 7 and data[i + 5] & 0x10:
                pcr = (data[i + 6] << 25) | (data[i + 7] << 17) | (data[i + 8] << 9) | (data[i + 9] << 1) | (data[i + 10] >> 7)
                last = self.last_pcr
                if last is not None and (pcr - last) % PCR_WRAP > PCR_STEP_MAX:
                    # The clock jumped: what came before is one segment; a new run starts with this packet.
                    if self.file is not None:
                        self.file.write(data[start:i])
                        self.seg_bytes += i - start
                        start = i
                        self.break_here(now)
                self.last_pcr = pcr
                if self.run_pcr0 is None:
                    self.run_pcr0 = pcr
                self.live_time(now, pcr)
                if self.file is not None and self.seg_pcr is None:
                    self.seg_pcr = pcr
                    self.seg_live_ms = max(self.live_time(now, pcr), self.last_live_ms + 1)
            if pid == t.video_pid and b1 & 0x40:
                key = keyframe(data[i:i + PKT], t.video_type)
                if key:
                    self.seen_key = True
                if self.file is None:
                    # A segment starts on a keyframe (a stream that never marks one: on any picture, after a wait).
                    if key or (not self.seen_key and now - self.started > 3.0):
                        start = i
                        self.open(now, self.last_pcr)
                    continue
                media = self.media_s()
                wall = now - self.seg_wall
                length = media if media is not None else wall
                if (key and length >= SEGMENT_S) or length >= MAX_SEGMENT_S or wall >= MAX_SEGMENT_S + 4:
                    self.file.write(data[start:i])
                    self.seg_bytes += i - start
                    start = i
                    self.cut(now, self.last_pcr)
        if self.file is not None:
            self.file.write(data[start:n])
            self.seg_bytes += n - start
        elif t.video_pid is None and t.pmt and now - self.started > 3.0:
            # No picture at all (radio): cut by the clock alone.
            self.open(now, self.last_pcr)
        if self.file is not None and t.video_pid is None:
            media = self.media_s()
            if (media if media is not None else now - self.seg_wall) >= SEGMENT_S:
                self.cut(now, self.last_pcr)

    started = 0.0


def aligned(buf):
    """(whole packets from the front of [buf], the rest). Junk before a run of packets is dropped."""
    n = len(buf)
    i = 0
    while i < n:
        if buf[i] == 0x47 and (i + PKT >= n or buf[i + PKT] == 0x47) and (i + 2 * PKT >= n or buf[i + 2 * PKT] == 0x47):
            break
        i = buf.find(b"\x47", i + 1)
        if i < 0:
            return b"", b""
    if i + PKT > n:
        return b"", buf[i:]
    # Whole packets while they stay in step.
    end = i + ((n - i) // PKT) * PKT
    j = i
    while j < end and buf[j] == 0x47:
        j += PKT
    if j < end:
        return buf[i:j], buf[j:]
    return buf[i:end], buf[end:]


def main(url, folder, window_s):
    os.makedirs(folder, exist_ok=True)
    rec = Recorder(folder, window_s)
    rec.started = time.time()
    u = urlsplit(url)
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=STALL_S)
    try:
        conn.request("GET", u.path + ("?" + u.query if u.query else ""), headers={"User-Agent": USER_AGENT, "Connection": "close"})
        resp = conn.getresponse()
        if resp.status != 200:
            sys.stderr.write("the stream answered %d\n" % resp.status)
            return 3
        rest = b""
        fed = time.time()
        while True:
            chunk = resp.read1(65536)
            if not chunk:
                sys.stderr.write("the stream ended\n")
                break
            now = time.time()
            data, rest = aligned(rest + chunk if rest else chunk)
            if len(rest) > 4 * PKT * 1024:
                rest = b""  # not MPEG-TS at all
            if data:
                rec.feed(data, now)
                fed = now
            elif now - fed > STALL_S:
                # (Dispatcharr set to hand out another format by default, and the address's own choice ignored.)
                sys.stderr.write("the stream isn't MPEG-TS\n")
                return 3
    except (OSError, http.client.HTTPException) as exc:
        sys.stderr.write("the stream stopped: %s\n" % (exc or type(exc).__name__))
    finally:
        try:
            rec.close(time.time())
        except OSError:
            pass
        try:
            conn.close()
        except Exception:
            pass
    return 2


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.stderr.write("usage: segmenter.py <url> <folder> <window seconds>\n")
        sys.exit(64)
    sys.exit(main(sys.argv[1], sys.argv[2], int(sys.argv[3])))
