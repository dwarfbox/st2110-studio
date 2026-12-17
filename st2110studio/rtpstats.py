"""Per-stream RTP statistics: loss, jitter, transit time and wander against PTP (TAI) time.

A monitor opens its own socket on a stream's multicast group and port and sees a copy of every
packet (multicast is delivered to every socket joined to the group, and PipeWire's rtp-source
binds with SO_REUSEADDR, so this does not take packets away from the audio). For senders the
same works through multicast loopback (rtp-sink runs with net.loop = true), which measures the
sender's own pacing.

Arrival times come from the kernel (SO_TIMESTAMPNS) and are moved onto TAI, the timescale the
RTP timestamps use (a=mediaclk:direct=0, so an RTP timestamp is TAI x clock rate, mod 2^32).

  jitter   RFC 3550 interarrival jitter: smoothed |change in transit| between packets.
  jitter p-p   peak-to-peak transit over the last second.
  transit  arrival time minus the time the RTP timestamp stands for: network delay plus the
           offset between the sender's and this machine's clocks. Only meaningful with PTP.
  wander   peak-to-peak of the 1-second mean transit over the last 60 s: slow movement that
           jitter averages away (clock steering, queueing that builds up and drains).
  drift    slope of the 1-second means over the same window, in ppm (us of transit per s).
"""
import collections
import socket
import struct
import threading
import time

SO_TIMESTAMPNS = 35
SO_BINDTODEVICE = 25
WANDER_WINDOW_S = 60


def _tai_offset_ns():
    return time.clock_gettime_ns(time.CLOCK_TAI) - time.time_ns()


class RtpMonitor:
    def __init__(self, *, group, port, ifname, ifaddr, rate=48000, source=None):
        self.group, self.port, self.ifname, self.ifaddr = group, int(port), ifname, ifaddr
        self.rate, self.source = rate, source
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self.error = ""
        self._reset()

    def _reset(self):
        self.packets = 0
        self.lost = 0
        self.reordered = 0
        self.last_rx = 0.0
        self.sender = None
        self._seq = None
        self._prev_transit = None
        self.jitter_us = 0.0
        self._sec = collections.deque()            # (arrival_s, transit_us) for the last second
        self._means = collections.deque()          # (t_s, mean transit us) per second, last 60 s
        self._bucket_start = None
        self._bucket = []
        self._rate_window = collections.deque()    # arrival times, for packets/s

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self._thread = threading.Thread(target=self._run, name=f"rtpstats-{self.group}", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _open(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        try:
            s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, self.ifname.encode() + b"\0")
        except OSError:
            pass  # best effort: without it, the same group arriving on another interface is counted too
        s.bind((self.group, self.port))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     socket.inet_aton(self.group) + socket.inet_aton(self.ifaddr or "0.0.0.0"))
        s.settimeout(0.5)
        return s

    def _run(self):
        try:
            sock = self._open()
        except OSError as e:
            self.error = f"stats unavailable: {e}"
            return
        tai_off, tai_off_at = _tai_offset_ns(), time.monotonic()
        try:
            while not self._stop.is_set():
                try:
                    data, anc, _, addr = sock.recvmsg(2048, 64)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if len(data) < 12 or (data[0] >> 6) != 2:
                    continue
                if self.source and addr[0] != self.source:
                    continue
                arrival_ns = None
                for level, kind, cdata in anc:
                    if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS and len(cdata) >= 16:
                        sec, nsec = struct.unpack("qq", cdata[:16])
                        arrival_ns = sec * 1_000_000_000 + nsec
                if arrival_ns is None:
                    arrival_ns = time.time_ns()
                if time.monotonic() - tai_off_at > 1:
                    tai_off, tai_off_at = _tai_offset_ns(), time.monotonic()
                seq, ts = struct.unpack("!HI", data[2:8])
                self._packet(arrival_ns + tai_off, seq, ts, addr[0])
        finally:
            sock.close()

    # ------------------------------------------------------------ per packet
    def _packet(self, tai_ns, seq, ts, src):
        rate = self.rate
        # transit: arrival (as an RTP timestamp on TAI) minus the packet's RTP timestamp, mod 2^32
        expected = (tai_ns * rate // 1_000_000_000) & 0xFFFFFFFF
        diff = (expected - ts) & 0xFFFFFFFF
        if diff >= 1 << 31:
            diff -= 1 << 32
        frac = (tai_ns * rate % 1_000_000_000) / 1_000_000_000    # sub-sample part of the arrival
        transit_us = (diff + frac) * 1e6 / rate
        now_s = tai_ns / 1e9
        with self._lock:
            self.packets += 1
            self.last_rx = time.time()
            self.sender = src
            if self._seq is not None:
                gap = (seq - self._seq) & 0xFFFF
                if gap == 0 or gap > 0x8000:
                    self.reordered += 1          # duplicate or late packet; keep the newer seq
                else:
                    self.lost += gap - 1
                    self._seq = seq
            else:
                self._seq = seq
            if self._prev_transit is not None:
                d = abs(transit_us - self._prev_transit)
                if d < 1_000_000:               # ignore clock steps / stream restarts
                    self.jitter_us += (d - self.jitter_us) / 16
            self._prev_transit = transit_us
            self._sec.append((now_s, transit_us))
            while self._sec and now_s - self._sec[0][0] > 1.0:
                self._sec.popleft()
            self._rate_window.append(now_s)
            while self._rate_window and now_s - self._rate_window[0] > 1.0:
                self._rate_window.popleft()
            if self._bucket_start is None:
                self._bucket_start = now_s
            if now_s - self._bucket_start >= 1.0:
                if self._bucket:
                    self._means.append((self._bucket_start, sum(self._bucket) / len(self._bucket)))
                while self._means and now_s - self._means[0][0] > WANDER_WINDOW_S:
                    self._means.popleft()
                self._bucket, self._bucket_start = [], now_s
            self._bucket.append(transit_us)

    # ------------------------------------------------------------ results
    def snapshot(self):
        with self._lock:
            age = time.time() - self.last_rx if self.last_rx else None
            sec = [t for _, t in self._sec]
            means = list(self._means)
            total = self.packets + self.lost
            snap = {
                "packets": self.packets, "lost": self.lost, "reordered": self.reordered,
                "loss_pct": 100.0 * self.lost / total if total else 0.0,
                "pps": len(self._rate_window), "age_s": age, "sender": self.sender,
                "jitter_us": self.jitter_us,
                "jitter_pp_us": (max(sec) - min(sec)) if len(sec) > 1 else None,
                "transit_ms": (sum(sec) / len(sec) / 1000) if sec else None,
                "wander_pp_us": None, "drift_ppm": None, "wander_window_s": 0,
                "error": self.error,
            }
        if len(means) >= 3:
            vals = [m for _, m in means]
            snap["wander_pp_us"] = max(vals) - min(vals)
            snap["wander_window_s"] = round(means[-1][0] - means[0][0]) + 1
            t0 = means[0][0]
            xs = [t - t0 for t, _ in means]
            mx, my = sum(xs) / len(xs), sum(vals) / len(vals)
            sxx = sum((x - mx) ** 2 for x in xs)
            if sxx > 0:
                snap["drift_ppm"] = sum((x - mx) * (y - my) for x, y in zip(xs, vals)) / sxx  # us/s == ppm
        return snap


def summary(snap, kind="receiver", loss=True):
    """One-line text for tables and tooltips."""
    if not snap:
        return ""
    if snap.get("error") and not snap["packets"]:
        return snap["error"]
    if not snap["packets"] or (snap["age_s"] is not None and snap["age_s"] > 1.5):
        return "no packets" if kind == "receiver" else "no packets seen (loopback)"
    parts = [f"jitter {snap['jitter_us']:.0f} µs"]
    if snap["jitter_pp_us"] is not None:
        parts[-1] += f" (p-p {snap['jitter_pp_us']:.0f})"
    if snap["wander_pp_us"] is not None:
        parts.append(f"wander {snap['wander_pp_us']:.0f} µs/{snap['wander_window_s']} s")
    if snap["drift_ppm"] is not None:
        parts.append(f"drift {snap['drift_ppm']:+.1f} ppm")
    if snap["transit_ms"] is not None:
        if abs(snap["transit_ms"]) < 1000:
            parts.append(f"transit {snap['transit_ms']:.2f} ms")
        else:
            # sender timestamps aren't on the same TAI time as this machine (e.g. a grandmaster on
            # an arbitrary timescale, or a sender not locked to PTP): absolute transit is meaningless
            parts.append(f"RTP time offset {snap['transit_ms'] / 1000:+.0f} s (not PTP-aligned)")
    if loss:
        parts.append(f"loss {snap['lost']} ({snap['loss_pct']:.2f}%)")
    return " · ".join(parts)
