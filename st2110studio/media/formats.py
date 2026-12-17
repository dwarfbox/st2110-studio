"""Video formats, their network bandwidth, and what this machine's GStreamer can do."""
import functools
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction

RTP_OVERHEAD = 1.045      # IP/UDP/RTP/RFC 4175 headers at ~1400-byte packets


@dataclass(frozen=True)
class VideoFormat:
    id: str
    width: int
    height: int
    rate: Fraction
    depth: int = 10       # bits per component; 4:2:2 => 2 * depth bits per pixel

    @property
    def label(self):
        r = float(self.rate)
        rs = f"{r:.2f}".rstrip("0").rstrip(".")
        return f"{self.width}x{self.height}p{rs} {self.depth}-bit"

    def raw_mbps(self):
        """ST 2110-20 bandwidth in Mbit/s (4:2:2 sampling)."""
        return self.width * self.height * 2 * self.depth * float(self.rate) * RTP_OVERHEAD / 1e6

    def jxs_mbps(self, bpp=3.0):
        """ST 2110-22 (JPEG XS) bandwidth in Mbit/s at `bpp` bits per pixel."""
        return self.width * self.height * bpp * float(self.rate) * RTP_OVERHEAD / 1e6

    def mbps(self, codec="raw", bpp=3.0):
        return self.raw_mbps() if codec == "raw" else self.jxs_mbps(bpp)


_R = {"23.98": Fraction(24000, 1001), "24": Fraction(24), "25": Fraction(25), "29.97": Fraction(30000, 1001),
      "30": Fraction(30), "50": Fraction(50), "59.94": Fraction(60000, 1001), "60": Fraction(60)}


def _f(w, h, r, depth=10):
    return VideoFormat(f"{w}x{h}p{r}-{depth}", w, h, _R[r], depth)


# Ordered small -> large. The low-res ones exist for slow links (they fit 100 Mbit/s).
FORMATS = [
    _f(320, 180, "25", 8), _f(480, 270, "25", 8), _f(640, 360, "25", 8),
    _f(960, 540, "25"), _f(960, 540, "29.97"),
    _f(1280, 720, "25"), _f(1280, 720, "29.97"), _f(1280, 720, "50"), _f(1280, 720, "59.94"),
    _f(1920, 1080, "25", 8), _f(1920, 1080, "25"), _f(1920, 1080, "29.97"),
    _f(1920, 1080, "50"), _f(1920, 1080, "59.94"),
]
BY_ID = {f.id: f for f in FORMATS}
DEFAULT_FORMAT = "1280x720p25-10"
LOWRES_FORMAT = "320x180p25-8"
JXS_BPP = 3.0


def get_format(fid):
    return BY_ID.get(fid) or BY_ID[DEFAULT_FORMAT]


def format_from_sdp(info):
    """VideoFormat from a parsed SDP's fmtp (any size/rate, not just presets)."""
    f = info.get("fmtp", {})
    try:
        w, h = int(f["width"]), int(f["height"])
        rate = Fraction(f.get("exactframerate", "25"))
        depth = int(f.get("depth", 10))
    except (KeyError, ValueError) as e:
        raise ValueError(f"SDP lacks video size/rate ({e})") from None
    for fmt in FORMATS:
        if (fmt.width, fmt.height, fmt.rate, fmt.depth) == (w, h, rate, depth):
            return fmt
    return VideoFormat(f"{w}x{h}-{depth}", w, h, rate, depth)


def link_mbps(ifname):
    """Negotiated link speed of an interface in Mbit/s, or None (Wi-Fi/virtual/unknown)."""
    try:
        with open(f"/sys/class/net/{ifname}/speed") as fh:
            v = int(fh.read().strip())
        return v if v > 0 else None
    except (OSError, ValueError):
        return None


def fits(mbps, ifname, used=0.0):
    """(ok, message) for adding a stream of `mbps` on an interface already carrying `used`."""
    link = link_mbps(ifname)
    if link is None:
        return True, ""
    budget = link * 0.9
    if mbps + used > budget:
        return False, (f"needs {mbps:,.0f} Mbit/s but {ifname} is a {link:,} Mbit/s link"
                       + (f" with {used:,.0f} already in use" if used else ""))
    return True, ""


# ------------------------------------------------------------------ GStreamer capabilities
NEEDED = {
    "core": ["videotestsrc", "audiotestsrc", "videoconvert", "videoscale", "videorate", "audioconvert",
             "audioresample", "udpsink", "udpsrc", "appsink", "intervideosrc", "intervideosink",
             "interaudiosrc", "interaudiosink"],
    "raw": ["rtpvrawpay", "rtpvrawdepay"],
    "audio": ["rtpL24pay", "rtpL16pay"],
    "file": ["uridecodebin3", "playbin3"],
    "screen": ["pipewiresrc"],
    "webcam": ["v4l2src"],
}
JXS_ENC = ("svtjpegxsenc",)
JXS_DEC = ("svtjpegxsdec",)
JXS_PAY = ("rtpjxsvpay", "rtpjxspay", "rtpjpegxspay")
JXS_DEPAY = ("rtpjxsvdepay", "rtpjxsdepay", "rtpjpegxsdepay")


@functools.lru_cache(maxsize=1)
def _elements():
    if not shutil.which("gst-inspect-1.0"):
        return set()
    try:
        out = subprocess.run(["gst-inspect-1.0"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    names = set()
    for line in out.splitlines():
        m = re.match(r"^[\w-]+:\s+([\w-]+):", line)
        if m:
            names.add(m.group(1))
    return names


def refresh_capabilities():
    _elements.cache_clear()


def first_available(names):
    els = _elements()
    return next((n for n in names if n in els), None)


def capabilities():
    """{feature: (available, reason)} for the GUI/API."""
    els = _elements()
    try:
        import gi  # noqa: F401
        gi_ok = True
    except ImportError:
        gi_ok = False

    def check(group):
        missing = [e for e in NEEDED[group] if e not in els]
        return (not missing, f"missing GStreamer elements: {', '.join(missing)}" if missing else "")

    res = {"gi": (gi_ok, "" if gi_ok else "python-gobject (gi) is not installed")}
    res["core"] = check("core")
    res["raw"] = check("raw")
    res["audio"] = check("audio")
    res["file"] = check("file")
    res["webcam"] = check("webcam")
    res["screen"] = check("screen")
    jxs = [first_available(JXS_ENC), first_available(JXS_DEC), first_available(JXS_PAY), first_available(JXS_DEPAY)]
    res["jxs"] = (all(jxs), "" if all(jxs) else
                  "JPEG XS needs the SVT-JPEG-XS encoder/decoder and RTP (RFC 9134) elements in GStreamer")
    if not os.environ.get("WAYLAND_DISPLAY") and not os.environ.get("DISPLAY"):
        res["screen"] = (False, "no desktop session")
    return res


def available(feature):
    c = capabilities()
    ok = c.get("gi", (False,))[0] and c.get("core", (False,))[0] and c.get(feature, (False,))[0]
    return ok


def why_unavailable(feature):
    c = capabilities()
    for k in ("gi", "core", feature):
        ok, why = c.get(k, (False, "unknown"))
        if not ok:
            return why
    return ""


def v4l2_devices():
    """[(path, name)] of video capture devices."""
    res = []
    for dev in sorted(os.listdir("/dev")) if os.path.isdir("/dev") else []:
        if not dev.startswith("video"):
            continue
        path = f"/dev/{dev}"
        name = dev
        try:
            with open(f"/sys/class/video4linux/{dev}/name") as fh:
                name = fh.read().strip()
            with open(f"/sys/class/video4linux/{dev}/index") as fh:
                if fh.read().strip() != "0":      # skip metadata nodes of the same camera
                    continue
        except OSError:
            pass
        res.append((path, name))
    return res
