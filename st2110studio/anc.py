"""ST 2110-40 ancillary data: RFC 8331 RTP packetization, SMPTE ST 12-2 ATC timecode.

Sender: one RTP packet per frame (progressive), 90 kHz timestamps aligned to TAI
(mediaclk:direct=0), carrying ATC timecode (DID 0x60/SDID 0x60) and optionally a
user text packet (DID 0x51/SDID 0x01, SMPTE "user application" range).
Receiver: decodes any RFC 8331 stream; shows timecode and a log of ANC packets.
"""
import logging
import random
import socket
import struct
import threading
import time
from collections import deque
from fractions import Fraction

from .util import tai_ns

log = logging.getLogger("anc")

DID_ATC, SDID_ATC = 0x60, 0x60
DID_TEXT, SDID_TEXT = 0x51, 0x01

RATES = {
    "23.98": Fraction(24000, 1001), "24": Fraction(24), "25": Fraction(25),
    "29.97": Fraction(30000, 1001), "30": Fraction(30), "50": Fraction(50),
    "59.94": Fraction(60000, 1001), "60": Fraction(60),
}

KNOWN_DIDS = {
    (0x60, 0x60): "ATC timecode (ST 12-2)",
    (0x61, 0x01): "CEA-708 captions (ST 334)",
    (0x61, 0x02): "CEA-608 captions (ST 334)",
    (0x41, 0x05): "AFD/Bar data (ST 2016)",
    (0x41, 0x07): "SCTE-104",
    (0x43, 0x05): "Subtitles OP-47",
    (DID_TEXT, SDID_TEXT): "User text",
}


# ------------------------------------------------------------------ 10-bit words
def word10(b):
    """8-bit value -> 10-bit ANC word with even parity in b8 and !b8 in b9."""
    b &= 0xFF
    p = bin(b).count("1") & 1
    return b | (p << 8) | ((p ^ 1) << 9)


def checksum10(words):
    s = sum(w & 0x1FF for w in words) & 0x1FF
    return s | ((((s >> 8) & 1) ^ 1) << 9)


class BitWriter:
    def __init__(self):
        self.bits = []

    def put(self, value, n):
        for i in range(n - 1, -1, -1):
            self.bits.append((value >> i) & 1)

    def align32(self):
        while len(self.bits) % 32:
            self.bits.append(0)

    def bytes(self):
        out = bytearray()
        for i in range(0, len(self.bits), 8):
            v = 0
            for b in self.bits[i:i + 8]:
                v = (v << 1) | b
            out.append(v << (8 - len(self.bits[i:i + 8])))
        return bytes(out)


class BitReader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def get(self, n):
        v = 0
        for _ in range(n):
            byte = self.data[self.pos >> 3]
            v = (v << 1) | ((byte >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def align32(self):
        self.pos = (self.pos + 31) // 32 * 32


# ------------------------------------------------------------------ ATC timecode
def frames_to_tc(frame_no, rate):
    """Frame count since midnight -> (h, m, s, f, drop_frame)."""
    fps = round(float(rate))
    drop = rate.denominator == 1001 and fps in (30, 60)
    if drop:
        d = fps // 15          # frames dropped per minute (2 or 4)
        per10 = fps * 600 - d * 9
        per1 = fps * 60 - d
        tens, rem = divmod(frame_no, per10)
        if rem > d:
            frame_no += d * 9 * tens + d * ((rem - d) // per1)
        else:
            frame_no += d * 9 * tens
    f = frame_no % fps
    s = (frame_no // fps) % 60
    m = (frame_no // (fps * 60)) % 60
    h = (frame_no // (fps * 3600)) % 24
    return h, m, s, f, drop


def atc_udw(h, m, s, f, drop, high_rate=False):
    """16 user data words of an ATC_LTC packet (ST 12-2)."""
    nibbles = [
        f % 10, (f // 10) | (0x4 if drop else 0),
        s % 10, s // 10,
        m % 10, m // 10,
        h % 10, h // 10,
    ]
    # DBB1 = 0x00 (ATC_LTC), DBB2 = 0x00; time nibbles in b7..b4 of odd words,
    # binary-group nibbles (zero) in even words. DBB bits in b3.
    udw = []
    for i in range(8):
        udw.append(nibbles[i] << 4)
        udw.append(0)
    return udw


def atc_decode(udw):
    if len(udw) < 16:
        return None
    n = [(udw[2 * i] >> 4) & 0xF for i in range(8)]
    f = n[0] + 10 * (n[1] & 0x3)
    drop = bool(n[1] & 0x4)
    s = n[2] + 10 * (n[3] & 0x7)
    m = n[4] + 10 * (n[5] & 0x7)
    h = n[6] + 10 * (n[7] & 0x3)
    sep = ";" if drop else ":"
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{f:02d}"


# ------------------------------------------------------------------ RFC 8331
def build_anc_payload(ext_seq, anc_packets, field=0):
    """anc_packets: list of (did, sdid, udw bytes list, line, h_offset)."""
    bw = BitWriter()
    body = BitWriter()
    for did, sdid, udw, line, hoff in anc_packets:
        body.put(0, 1)               # C: luma
        body.put(line, 11)
        body.put(hoff, 12)
        body.put(0, 1)               # S
        body.put(0, 7)               # StreamNum
        words = [word10(did), word10(sdid), word10(len(udw))] + [word10(u) for u in udw]
        for w in words:
            body.put(w, 10)
        body.put(checksum10(words), 10)
        body.align32()
    body_bytes = body.bytes()
    bw.put(ext_seq & 0xFFFF, 16)
    bw.put(len(body_bytes), 16)      # Length: octets after the payload header
    bw.put(len(anc_packets), 8)
    bw.put(field, 2)
    bw.put(0, 22)
    return bw.bytes() + body_bytes


def parse_anc_payload(data):
    """-> (ext_seq, field, [ {did, sdid, udw:[...], line, hoff, checksum_ok} ])."""
    if len(data) < 8:
        raise ValueError("short payload")
    ext_seq, length, count = struct.unpack("!HHB", data[:5])
    field = data[5] >> 6
    br = BitReader(data[8:8 + length])
    pkts = []
    for _ in range(count):
        br.get(1)
        line = br.get(11)
        hoff = br.get(12)
        br.get(8)
        did = br.get(10)
        sdid = br.get(10)
        dc = br.get(10)
        n = dc & 0xFF
        udw = [br.get(10) for _ in range(n)]
        cs = br.get(10)
        ok = checksum10([did, sdid, dc] + udw) == cs
        br.align32()
        pkts.append({"did": did & 0xFF, "sdid": sdid & 0xFF, "udw": [u & 0xFF for u in udw],
                     "line": line, "hoff": hoff, "checksum_ok": ok})
    return ext_seq, field, pkts


def _mcast_socket_tx(ifaddr, ttl):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    if ifaddr:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ifaddr))
        s.bind((ifaddr, 0))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 34 << 2)  # DSCP AF41 (ST 2110 typical)
    return s


def _mcast_socket_rx(group, port, ifaddr, source=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((group, port))
    if source and source != "0.0.0.0":
        # IP_ADD_SOURCE_MEMBERSHIP = 39 on Linux: struct ip_mreq_source {imr_multiaddr, imr_interface, imr_sourceaddr}
        mreq = socket.inet_aton(group) + socket.inet_aton(ifaddr or "0.0.0.0") + socket.inet_aton(source)
        try:
            s.setsockopt(socket.IPPROTO_IP, 39, mreq)
        except OSError:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                         socket.inet_aton(group) + socket.inet_aton(ifaddr or "0.0.0.0"))
    else:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     socket.inet_aton(group) + socket.inet_aton(ifaddr or "0.0.0.0"))
    s.settimeout(0.5)
    return s


class AncSender:
    def __init__(self, *, dest_ip, port, ifaddr, rate="25", text="", payload=100, ttl=32, tc_offset_s=None):
        self.dest = (dest_ip, int(port))
        self.ifaddr = ifaddr
        self.rate = RATES[rate]
        self.text = text
        self.payload = payload
        self.ttl = ttl
        # Timecode = local time of day by default (ST 2059-1 style, from PTP/TAI minus UTC and tz)
        self.tc_offset_s = tc_offset_s
        self.ssrc = random.getrandbits(32)
        self.seq = random.getrandbits(32)
        self.stop_evt = threading.Event()
        self.thread = None
        self.packets_sent = 0
        self.last_tc = ""

    def start(self):
        self.sock = _mcast_socket_tx(self.ifaddr, self.ttl)
        self.thread = threading.Thread(target=self._run, name="anc-tx", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        if self.thread:
            self.thread.join(2)
        try:
            self.sock.close()
        except Exception:
            pass

    def did_sdids(self):
        d = [(DID_ATC, SDID_ATC)]
        if self.text:
            d.append((DID_TEXT, SDID_TEXT))
        return d

    def _run(self):
        rate = self.rate
        tai_utc = round((time.clock_gettime_ns(time.CLOCK_TAI) - time.time_ns()) / 1e9)
        while not self.stop_evt.is_set():
            now = tai_ns()
            frame = (now * rate.numerator) // (rate.denominator * 1_000_000_000) + 1
            t_frame = frame * rate.denominator * 1_000_000_000 // rate.numerator
            delay = (t_frame - tai_ns()) / 1e9
            if delay > 0:
                if self.stop_evt.wait(delay):
                    break
            # Timecode from time of day (UTC -> local) at this frame
            utc_s = t_frame / 1e9 - tai_utc
            off = self.tc_offset_s if self.tc_offset_s is not None else -time.altzone if time.localtime(utc_s).tm_isdst else -time.timezone
            day_s = (utc_s + off) % 86400
            tc_frame = int(Fraction(day_s).limit_denominator(1_000_000) * rate)
            h, m, s, f, drop = frames_to_tc(tc_frame, rate)
            self.last_tc = f"{h:02d}:{m:02d}:{s:02d}{';' if drop else ':'}{f:02d}"
            anc = [(DID_ATC, SDID_ATC, atc_udw(h, m, s, f, drop), 9, 0)]
            if self.text:
                udw = list(self.text.encode("utf-8")[:255])
                anc.append((DID_TEXT, SDID_TEXT, udw, 10, 0))
            ts = (t_frame * 90000 // 1_000_000_000) & 0xFFFFFFFF
            self.seq = (self.seq + 1) & 0xFFFFFFFF
            hdr = struct.pack("!BBHII", 0x80, 0x80 | self.payload, self.seq & 0xFFFF, ts, self.ssrc)
            pkt = hdr + build_anc_payload(self.seq >> 16, anc)
            try:
                self.sock.sendto(pkt, self.dest)
                self.packets_sent += 1
            except OSError as e:
                log.warning("anc send failed: %s", e)
                self.stop_evt.wait(1)


class AncReceiver:
    def __init__(self, *, group, port, ifaddr, source=None):
        self.group, self.port, self.ifaddr, self.source = group, int(port), ifaddr, source
        self.stop_evt = threading.Event()
        self.thread = None
        self.packets = 0
        self.errors = 0
        self.lost = 0
        self.last_tc = ""
        self.last_text = ""
        self.last_rx = 0.0
        self.sender = None
        self.log = deque(maxlen=200)
        self.did_counts = {}
        self._last_seq = None

    def start(self):
        self.sock = _mcast_socket_rx(self.group, self.port, self.ifaddr, self.source)
        self.thread = threading.Thread(target=self._run, name="anc-rx", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        if self.thread:
            self.thread.join(2)
        try:
            self.sock.close()
        except Exception:
            pass

    def _run(self):
        while not self.stop_evt.is_set():
            try:
                data, addr = self.sock.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 12 or (data[0] >> 6) != 2:
                self.errors += 1
                continue
            cc = data[0] & 0x0F
            seq, ts = struct.unpack("!HI", data[2:8])
            off = 12 + 4 * cc
            if self._last_seq is not None:
                gap = (seq - self._last_seq - 1) & 0xFFFF
                if 0 < gap < 1000:
                    self.lost += gap
            self._last_seq = seq
            try:
                _, field, pkts = parse_anc_payload(data[off:])
            except (ValueError, IndexError):
                self.errors += 1
                continue
            self.packets += 1
            self.last_rx = time.time()
            self.sender = addr[0]
            for p in pkts:
                key = (p["did"], p["sdid"])
                self.did_counts[key] = self.did_counts.get(key, 0) + 1
                if key == (DID_ATC, SDID_ATC):
                    self.last_tc = atc_decode(p["udw"]) or ""
                    desc = f"TC {self.last_tc}"
                elif key == (DID_TEXT, SDID_TEXT):
                    self.last_text = bytes(p["udw"]).decode("utf-8", "replace")
                    desc = f"text {self.last_text!r}"
                else:
                    desc = " ".join(f"{u:02X}" for u in p["udw"][:16])
                if not p["checksum_ok"]:
                    self.errors += 1
                    desc += " [BAD CHECKSUM]"
                name = KNOWN_DIDS.get(key, "unknown")
                self.log.append(f"ts={ts} line={p['line']} DID=0x{p['did']:02X} SDID=0x{p['sdid']:02X} ({name}) {desc}")
