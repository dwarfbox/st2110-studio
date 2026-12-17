"""ST 2110-30 audio engine on top of PipeWire.

One PipeWire process runs a driver node clocked from CLOCK_TAI (which ptp4l keeps on
PTP time). Every sender/receiver runs as its own small PipeWire process loading
module-rtp-sink / module-rtp-source in the same node group, so it can be restarted
independently when NMOS IS-05 changes its transport parameters.
"""
import json
import logging
import os
import signal
import subprocess
import threading
import time

from .util import RUNTIME_DIR, run

log = logging.getLogger("audio")

GROUP = "st2110studio.ptp"
FORMATS = {"L24": "S24BE", "L16": "S16BE"}


def _q(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


class PwProcess:
    """A supervised `pipewire -c <conf>` child process."""

    def __init__(self, name, conf_text):
        self.name = name
        self.conf_text = conf_text
        self.proc = None
        self.log_path = os.path.join(RUNTIME_DIR, f"{name}.log")
        self.conf_path = os.path.join(RUNTIME_DIR, f"{name}.conf")

    def start(self):
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        with open(self.conf_path, "w") as f:
            f.write(self.conf_text)
        logf = open(self.log_path, "w")
        self.proc = subprocess.Popen(["pipewire", "-c", self.conf_path], stdout=logf,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        logf.close()
        log.debug("started %s pid %s", self.name, self.proc.pid)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def tail(self, n=5):
        try:
            with open(self.log_path) as f:
                return f.read().splitlines()[-n:]
        except OSError:
            return []


DRIVER_CONF = f"""
context.properties = {{ log.level = 2 }}
context.spa-libs = {{ support.* = support/libspa-support }}
context.objects = [
  {{ factory = spa-node-factory
     args = {{
       factory.name    = support.node.driver
       node.name       = st2110studio-ptp-driver
       node.description = "ST2110 Studio PTP clock"
       node.group      = {GROUP}
       priority.driver = 100000
       clock.name      = "clock.system.st2110studio"
       clock.id        = tai
       resync.ms       = 1.5
       object.export   = true
     }}
  }}
]
context.modules = [
  {{ name = libpipewire-module-rt args = {{ nice.level = -11 }} flags = [ ifexists nofail ] }}
  {{ name = libpipewire-module-protocol-native }}
  {{ name = libpipewire-module-client-node }}
  {{ name = libpipewire-module-spa-node-factory }}
  {{ name = libpipewire-module-adapter }}
]
"""

BASE_MODULES = """
  { name = libpipewire-module-rt args = { nice.level = -11 } flags = [ ifexists nofail ] }
  { name = libpipewire-module-protocol-native }
  { name = libpipewire-module-client-node }
  { name = libpipewire-module-adapter }
"""


def sender_conf(*, node_name, label, ifname, dest_ip, port, channels, encoding, ptime,
                payload, ttl, channel_names, ts_refclk, latency_ms=3):
    names = "[ " + " ".join(_q(n) for n in channel_names) + " ]"
    return f"""
context.properties = {{ log.level = 2 }}
context.modules = [
{BASE_MODULES}
  {{ name = libpipewire-module-rtp-sink
     args = {{
       local.ifname     = {_q(ifname)}
       destination.ip   = {_q(dest_ip)}
       destination.port = {int(port)}
       net.mtu  = 1500
       net.ttl  = {int(ttl)}
       net.loop = true
       sess.min-ptime = {ptime}
       sess.max-ptime = {ptime}
       sess.name  = {_q(label)}
       sess.media = "audio"
       sess.ts-refclk = {_q(ts_refclk)}
       sess.latency.msec = {latency_ms}
       audio.format   = {_q(FORMATS[encoding])}
       audio.rate     = 48000
       audio.channels = {int(channels)}
       node.channel-names = {names}
       stream.props = {{
         node.name        = {_q(node_name)}
         node.description = {_q(label)}
         media.class      = "Audio/Sink"
         node.virtual     = false
         device.api       = aes67
         node.always-process = true
         node.group       = {GROUP}
         rtp.payload      = {int(payload)}
         sess.ts-offset   = 0
         sess.ts-direct   = true
         rtp.fetch-ts-refclk = false
       }}
     }}
  }}
]
"""


def receiver_conf(*, node_name, label, ifname, source_ip, port, channels, encoding,
                  channel_names, latency_ms=3):
    names = "[ " + " ".join(_q(n) for n in channel_names) + " ]"
    return f"""
context.properties = {{ log.level = 2 }}
context.modules = [
{BASE_MODULES}
  {{ name = libpipewire-module-rtp-source
     args = {{
       local.ifname = {_q(ifname)}
       source.ip    = {_q(source_ip)}
       source.port  = {int(port)}
       sess.latency.msec = {latency_ms}
       sess.ignore-ssrc  = true
       sess.media     = "audio"
       audio.format   = {_q(FORMATS.get(encoding, "S24BE"))}
       audio.rate     = 48000
       audio.channels = {int(channels)}
       node.channel-names = {names}
       stream.props = {{
         node.name        = {_q(node_name)}
         node.description = {_q(label)}
         media.class      = "Audio/Source"
         node.virtual     = false
         device.api       = aes67
         node.group       = {GROUP}
       }}
     }}
  }}
]
"""


class AudioEngine:
    def __init__(self):
        self.driver = None
        self.procs = {}          # stream id -> PwProcess
        self.lock = threading.RLock()
        self._ports_cache = (0, None)

    @staticmethod
    def kill_leftovers():
        """Stop PipeWire children left behind by a previous run that crashed."""
        prefix = f"pipewire\0-c\0{RUNTIME_DIR}/".encode()
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    if f.read().startswith(prefix):
                        os.kill(int(pid), signal.SIGTERM)
                        log.info("stopped leftover PipeWire process %s", pid)
            except (OSError, ProcessLookupError):
                pass

    def start_driver(self):
        with self.lock:
            if self.driver and self.driver.alive():
                return
            if self.driver is None:
                self.kill_leftovers()
                time.sleep(0.2)
            self.driver = PwProcess("driver", DRIVER_CONF)
            self.driver.start()

    def start_stream(self, sid, conf_text):
        with self.lock:
            self.stop_stream(sid)
            p = PwProcess(f"stream-{sid[:8]}", conf_text)
            p.start()
            self.procs[sid] = p
            self._ports_cache = (0, None)

    def stop_stream(self, sid):
        with self.lock:
            p = self.procs.pop(sid, None)
            if p:
                p.stop()
                self._ports_cache = (0, None)

    def stream_alive(self, sid):
        p = self.procs.get(sid)
        return bool(p and p.alive())

    def stream_log(self, sid):
        p = self.procs.get(sid)
        return p.tail() if p else []

    def shutdown(self):
        with self.lock:
            for sid in list(self.procs):
                self.stop_stream(sid)
            if self.driver:
                self.driver.stop()
                self.driver = None

    # ---------------- PipeWire graph inspection & linking (used by IS-08) -------------
    def ports(self, max_age=1.0):
        """{node_name: {'in': [port names in channel order], 'out': [...]}} (non-monitor ports)."""
        ts, cached = self._ports_cache
        if cached is not None and time.time() - ts < max_age:
            return cached
        rc, out, _ = run(["pw-dump"], timeout=5)
        res = {}
        if rc == 0:
            try:
                objs = json.loads(out)
            except ValueError:
                objs = []
            nodes = {o["id"]: o["info"]["props"].get("node.name")
                     for o in objs if o.get("type") == "PipeWire:Interface:Node" and o.get("info")}
            ports = []
            for o in objs:
                if o.get("type") != "PipeWire:Interface:Port" or not o.get("info"):
                    continue
                p = o["info"]["props"]
                if str(p.get("port.monitor", "false")).lower() == "true":
                    continue
                node = nodes.get(int(p.get("node.id", -1)))
                if not node:
                    continue
                d = "in" if p.get("port.direction") == "in" else "out"
                ports.append((node, d, int(p.get("port.id", 0)), p.get("port.name")))
            for node, d, pid, name in sorted(ports):
                res.setdefault(node, {"in": [], "out": []})[d].append(name)
        self._ports_cache = (time.time(), res)
        return res

    def links(self):
        """Set of (out 'node:port', in 'node:port')."""
        rc, out, _ = run(["pw-link", "-l"], timeout=5)
        res = set()
        if rc != 0:
            return res
        cur = None
        for line in out.splitlines():
            if not line.startswith(" "):
                cur = line.strip()
            elif cur and line.strip().startswith("|->"):
                res.add((cur, line.strip()[3:].strip()))
        return res

    def link(self, src, dst):
        rc, _, err = run(["pw-link", src, dst])
        if rc != 0 and "File exists" not in err:
            log.warning("pw-link %s -> %s failed: %s", src, dst, err.strip())

    def unlink(self, src, dst):
        run(["pw-link", "-d", src, dst])

    @staticmethod
    def default_device(kind):
        rc, out, _ = run(["pactl", f"get-default-{kind}"])
        return out.strip() if rc == 0 else None
