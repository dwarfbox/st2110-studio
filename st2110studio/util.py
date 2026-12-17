"""Small shared helpers: time, ids, network interface info, logging."""
import json
import logging
import os
import subprocess
import threading
import time
import uuid
from collections import deque

APP_NAME = "st2110-studio"
CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), APP_NAME)
RUNTIME_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/{APP_NAME}-{os.getuid()}"), APP_NAME)

log = logging.getLogger(APP_NAME)


class RingLogHandler(logging.Handler):
    """Keeps the last N log lines so the GUI can show them."""

    def __init__(self, size=500):
        super().__init__()
        self.lines = deque(maxlen=size)
        self.counter = 0
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.lines.append(self.format(record))
        self.counter += 1


ring_log = RingLogHandler()


def setup_logging(verbose=False):
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(ring_log.formatter)
    root.addHandler(sh)
    root.addHandler(ring_log)
    logging.getLogger("zeroconf").setLevel(logging.WARNING)


def tai_ns():
    return time.clock_gettime_ns(time.CLOCK_TAI)


_ver_lock = threading.Lock()
_last_ver = 0


def nmos_version():
    """Monotonic '<seconds>:<nanoseconds>' TAI timestamp for NMOS resource versions."""
    global _last_ver
    with _ver_lock:
        now = max(tai_ns(), _last_ver + 1)
        _last_ver = now
    return f"{now // 1_000_000_000}:{now % 1_000_000_000}"


def tai_from_version(v):
    s, ns = v.split(":")
    return int(s) * 1_000_000_000 + int(ns)


def new_id():
    return str(uuid.uuid4())


def run(cmd, timeout=10, check=False):
    """Run a command, return (rc, stdout, stderr)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed: {p.stderr.strip()}")
    return p.returncode, p.stdout, p.stderr


def list_interfaces():
    """[{name, ipv4, mac, up, phc}] for non-loopback interfaces."""
    rc, out, _ = run(["ip", "-j", "addr", "show"])
    res = []
    if rc != 0:
        return res
    for d in json.loads(out):
        name = d.get("ifname")
        if name == "lo":
            continue
        ipv4 = [a["local"] for a in d.get("addr_info", []) if a.get("family") == "inet"]
        res.append({
            "name": name,
            "ipv4": ipv4[0] if ipv4 else None,
            "prefixlen": next((a["prefixlen"] for a in d.get("addr_info", []) if a.get("family") == "inet"), 24),
            "mac": d.get("address", "00:00:00:00:00:00"),
            "master": d.get("master"),         # bond/bridge this port is enslaved to
            "up": "UP" in d.get("flags", []),
            "phc": os.path.isdir(f"/sys/class/net/{name}/device/ptp"),
        })
    return res


def timestamping_caps(name):
    """Timestamping capabilities `ethtool -T` reports for an interface, e.g. {'software-transmit',
    'software-receive', 'software-system-clock'}. None if unknown (no ethtool, or the query failed)."""
    rc, out, _ = run(["ethtool", "-T", name])
    if rc != 0:
        return None
    caps, in_caps = set(), False
    for line in out.splitlines():
        if line.startswith("Capabilities:"):
            in_caps = True
        elif in_caps:
            if not line[:1].isspace():
                break
            if line.strip():
                caps.add(line.split()[0])
    return caps


# ptp4l's software timestamping needs all three (SOF_TIMESTAMPING_{TX,RX}_SOFTWARE + SOFTWARE).
SOFTWARE_TS_CAPS = ("software-transmit", "software-receive", "software-system-clock")


def missing_software_ts(name):
    """Capabilities ptp4l's software mode needs that this interface lacks ([] if fine or unknown)."""
    caps = timestamping_caps(name)
    if caps is None:
        return []
    return [c for c in SOFTWARE_TS_CAPS if c not in caps]


def ip_interface(name):
    """The interface carrying IP for `name`: itself if it has an IPv4 address, else the bond or
    bridge it is enslaved to (e.g. eth2 -> bond0 -> br0 on Unraid), else `name` unchanged.
    NMOS endpoints, mDNS and multicast need the address; a bonded/bridged port has none."""
    by_name = {i["name"]: i for i in list_interfaces()}
    cur = name
    for _ in range(4):
        info = by_name.get(cur)
        if not info:
            break
        if info["ipv4"]:
            return cur
        if not info.get("master"):
            break
        cur = info["master"]
    return name


def default_interface():
    rc, out, _ = run(["ip", "-j", "route", "show", "default"])
    if rc == 0:
        try:
            routes = json.loads(out)
            if routes:
                return ip_interface(routes[0]["dev"])
        except (ValueError, KeyError):
            pass
    ifs = [i for i in list_interfaces() if i["up"] and i["ipv4"]]
    return ifs[0]["name"] if ifs else "lo"


def interface_info(name):
    for i in list_interfaces():
        if i["name"] == name:
            return i
    return {"name": name, "ipv4": "127.0.0.1", "mac": "00:00:00:00:00:00", "up": False, "phc": False, "prefixlen": 8}


def suggest_multicast(used, prefix="239.69"):
    """Pick an unused multicast address in 239.69.x.y (AES67 convention)."""
    import random
    for _ in range(1000):
        ip = f"{prefix}.{random.randint(1, 254)}.{random.randint(1, 254)}"
        if ip not in used:
            return ip
    return f"{prefix}.0.1"
