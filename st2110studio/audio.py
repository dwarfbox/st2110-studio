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


def parse_pw_dump(text):
    """pw-dump's objects as one list. When the graph changes while it runs (a stream starting,
    a level meter updating), pw-dump 1.0 prints extra JSON arrays with the changes after the
    first one, so the output is not a single JSON document. Read them all and merge by id:
    later entries replace earlier ones, and an entry with "info": null means removed."""
    dec = json.JSONDecoder()
    objs, i, n = {}, 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        try:
            part, i = dec.raw_decode(text, i)
        except ValueError:
            break
        for o in part if isinstance(part, list) else []:
            if not isinstance(o, dict) or "id" not in o:
                continue
            if o.get("info") is None and o.get("type") is None:
                objs.pop(o["id"], None)
            elif o["id"] in objs and o.get("type") is None:
                objs[o["id"]].update({k: v for k, v in o.items() if v is not None})
            else:
                objs[o["id"]] = o
    return list(objs.values())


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
       # How far the driver may drift from CLOCK_TAI before it resets. 1.5 ms was too tight
       # without real-time scheduling: late timer wake-ups (powersave CPUs, no RT priority)
       # tripped it hundreds of times a minute, and every reset glitched the streams.
       resync.ms       = 10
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
        self._devices = {}       # hardware audio nodes, refreshed with the port cache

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
        """{node_name: {'in': [port names in channel order], 'out': [...], 'monitor': [...]}}.
        'monitor' holds a sink's monitor ports (output ports carrying what the sink plays)."""
        ts, cached = self._ports_cache
        if cached is not None and time.time() - ts < max_age:
            return cached
        rc, out, _ = run(["pw-dump"], timeout=5)
        res = {}
        if rc == 0:
            objs = parse_pw_dump(out)
            nodes = {o["id"]: o["info"]["props"].get("node.name")
                     for o in objs if o.get("type") == "PipeWire:Interface:Node" and o.get("info")}
            self._devices = self._hardware_nodes(objs)
            ports = []
            for o in objs:
                if o.get("type") != "PipeWire:Interface:Port" or not o.get("info"):
                    continue
                p = o["info"]["props"]
                node = nodes.get(int(p.get("node.id", -1)))
                if not node:
                    continue
                if str(p.get("port.monitor", "false")).lower() == "true":
                    d = "monitor"
                else:
                    d = "in" if p.get("port.direction") == "in" else "out"
                ports.append((node, d, int(p.get("port.id", 0)), p.get("port.name")))
            for node, d, pid, name in sorted(ports):
                res.setdefault(node, {"in": [], "out": [], "monitor": []})[d].append(name)
        self._ports_cache = (time.time(), res)
        return res

    @staticmethod
    def _hardware_nodes(objs):
        """{node.name: {description, nick, api, dirs}} for audio nodes backed by a device
        (sound cards, USB interfaces, Bluetooth, ...), not apps, virtual sinks or our own streams."""
        res = {}
        for o in objs:
            if o.get("type") != "PipeWire:Interface:Node" or not o.get("info"):
                continue
            p = o["info"]["props"]
            name, mc, api = p.get("node.name") or "", p.get("media.class") or "", p.get("device.api")
            if not api or api == "aes67" or name.startswith("st2110") or "Virtual" in mc:
                continue
            if not p.get("device.id") and api not in ("alsa", "bluez5", "jack"):
                continue
            dirs = set()
            if mc in ("Audio/Source", "Audio/Duplex"):
                dirs.add("in")      # the device captures: an input to the routing matrix
            if mc in ("Audio/Sink", "Audio/Duplex"):
                dirs.add("out")
            if dirs:
                res[name] = {"description": p.get("node.description") or name,
                             "nick": p.get("node.nick") or "", "api": api, "dirs": dirs}
        return res

    def devices(self, max_age=1.0):
        """Hardware audio nodes currently in the graph (see _hardware_nodes)."""
        self.ports(max_age)
        return dict(self._devices)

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
