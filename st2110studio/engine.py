"""Stream model and the engine tying audio, ancillary, PTP and NMOS together."""
import logging
import threading
import time

from . import audio as audio_mod
from .anc import AncReceiver, AncSender, RATES
from .ptp import PtpManager
from .rtpstats import RtpMonitor
from .sdp import build_anc_sdp, build_audio_sdp, parse_sdp
from .util import interface_info, new_id, nmos_version, suggest_multicast

log = logging.getLogger("engine")

ESSENCES = ("audio", "anc")
# Receiver playout buffer. 3 ms suits a dedicated real-time box; a desktop or laptop without
# real-time scheduling needs room for late wake-ups. A stream can override it with "latency_ms".
RECEIVER_LATENCY_MS = 10


class Stream:
    """A sender or receiver. `d` is the persisted dict; the rest is runtime state."""

    def __init__(self, d):
        self.d = d
        self.version = nmos_version()
        self.anc = None            # AncSender / AncReceiver
        self.mon = None            # RtpMonitor (audio streams): jitter, wander, loss
        self.error = ""
        self.started_at = 0
        self.activation = {"mode": None, "requested_time": None, "activation_time": None}

    # convenient accessors
    def __getattr__(self, k):
        try:
            return self.__dict__["d"][k]
        except KeyError:
            raise AttributeError(k) from None

    @property
    def node_name(self):
        return f"st2110-{'tx' if self.kind == 'sender' else 'rx'}-{self.id[:8]}"

    def channel_labels(self):
        n = self.d.get("channels", 2) if self.essence == "audio" else 0
        return self.d.get("channel_names") or [f"CH{i + 1}" for i in range(n)]

    def touch(self):
        self.version = nmos_version()


class Engine:
    def __init__(self, config):
        self.cfg = config
        self.audio = audio_mod.AudioEngine()
        self.ptp = PtpManager(config)
        self.streams = {}
        self.lock = threading.RLock()
        self.listeners = []        # callables(event: str, stream_id or None)
        self.sdp_versions = {}
        self._stop = threading.Event()
        self._refclk = None
        for d in config["streams"]:
            s = Stream(d)
            self.streams[s.id] = s

    # ------------------------------------------------------------ lifecycle
    @property
    def iface(self):
        return interface_info(self.cfg["interface"])

    def start(self):
        self.audio.start_driver()
        time.sleep(0.3)
        with self.lock:
            for s in self.streams.values():
                self._apply(s)
        threading.Thread(target=self._monitor, name="engine-monitor", daemon=True).start()

    def shutdown(self):
        self._stop.set()
        with self.lock:
            for s in self.streams.values():
                self._stop_stream(s)
        self.audio.shutdown()

    def notify(self, event, sid=None):
        for cb in list(self.listeners):
            try:
                cb(event, sid)
            except Exception:  # noqa: BLE001
                log.exception("listener failed")

    def _save(self):
        with self.lock:
            self.cfg.data["streams"] = [s.d for s in self.streams.values()]
        self.cfg.save()

    def _monitor(self):
        """Poll PTP; restart crashed stream processes; bump SDP versions when the GM changes."""
        while not self._stop.wait(2.0):
            try:
                self.ptp.status()
            except Exception:  # noqa: BLE001
                log.exception("ptp status failed")
            ref = self.ptp.refclk()
            if ref != self._refclk:
                self._refclk = ref
                log.info("PTP reference now %s", ref or "unlocked (traceable)")
                with self.lock:
                    for s in self.streams.values():
                        if s.kind == "sender":
                            s.touch()
                self.notify("senders-changed")
            with self.lock:
                if self.audio.driver and not self.audio.driver.alive():
                    log.warning("PipeWire driver exited; restarting")
                    self.audio.start_driver()
                for s in self.streams.values():
                    if s.essence == "audio" and self.is_running(s) is False and self._should_run(s) \
                            and time.time() - s.started_at > 5:
                        s.error = " / ".join(self.audio.stream_log(s.id)[-2:]) or "process exited"
                        log.warning("stream %s exited (%s); restarting", s.label, s.error)
                        self._apply(s)

    # ------------------------------------------------------------ state helpers
    def _should_run(self, s):
        if not s.d.get("enabled", True):
            return False
        if s.kind == "sender":
            return bool(s.d.get("rtp_enabled", True))
        return bool(s.d.get("multicast_ip")) and bool(s.d.get("rtp_enabled", True))

    def is_running(self, s):
        if not self._should_run(s):
            return None
        if s.essence == "audio":
            return self.audio.stream_alive(s.id)
        return s.anc is not None

    def _stop_stream(self, s):
        if s.mon:
            s.mon.stop()
            s.mon = None
        if s.essence == "audio":
            self.audio.stop_stream(s.id)
        if s.anc:
            s.anc.stop()
            s.anc = None

    def _apply(self, s):
        """(Re)start or stop the stream to match its config."""
        self._stop_stream(s)
        s.error = ""
        if not self._should_run(s):
            return
        ifc = self.iface
        s.started_at = time.time()
        try:
            if s.essence == "audio" and s.kind == "sender":
                ref = self.ptp.refclk()
                ts = f"ptp=IEEE1588-2008:{ref['gmid']}:{ref['domain']}" if ref else "ptp=traceable"
                conf = audio_mod.sender_conf(
                    node_name=s.node_name, label=s.label, ifname=ifc["name"], dest_ip=s.dest_ip,
                    port=s.dest_port, channels=s.channels, encoding=s.encoding, ptime=1,
                    payload=97, ttl=s.d.get("ttl", 32), channel_names=s.channel_labels(), ts_refclk=ts)
                self.audio.start_stream(s.id, conf)
                s.mon = RtpMonitor(group=s.dest_ip, port=s.dest_port, ifname=ifc["name"], ifaddr=ifc["ipv4"])
                s.mon.start()
            elif s.essence == "audio":
                conf = audio_mod.receiver_conf(
                    node_name=s.node_name, label=s.label, ifname=ifc["name"], source_ip=s.multicast_ip,
                    port=s.port, channels=s.channels, encoding=s.d.get("encoding", "L24"),
                    channel_names=s.channel_labels(),
                    latency_ms=s.d.get("latency_ms", RECEIVER_LATENCY_MS))
                self.audio.start_stream(s.id, conf)
                s.mon = RtpMonitor(group=s.multicast_ip, port=s.port, ifname=ifc["name"], ifaddr=ifc["ipv4"],
                                   source=s.d.get("source_ip"))
                s.mon.start()
            elif s.kind == "sender":
                s.anc = AncSender(dest_ip=s.dest_ip, port=s.dest_port, ifaddr=ifc["ipv4"],
                                  rate=s.anc_rate, text=s.d.get("anc_text", ""), ttl=s.d.get("ttl", 32))
                s.anc.start()
            else:
                s.anc = AncReceiver(group=s.multicast_ip, port=s.port, ifaddr=ifc["ipv4"],
                                    source=s.d.get("source_ip"))
                s.anc.start()
        except Exception as e:  # noqa: BLE001
            s.error = str(e)
            log.exception("failed to start %s", s.label)

    # ------------------------------------------------------------ public API
    def list(self, kind=None, essence=None):
        with self.lock:
            return [s for s in self.streams.values()
                    if (kind is None or s.kind == kind) and (essence is None or s.essence == essence)]

    def get(self, sid):
        return self.streams.get(sid)

    def used_multicast(self):
        return {s.d.get("dest_ip") for s in self.streams.values() if s.kind == "sender"}

    def add_sender(self, essence, label, *, channels=2, encoding="L24", dest_ip=None, dest_port=5004,
                   anc_rate="25", anc_text="", ttl=32):
        assert essence in ESSENCES
        d = {"id": new_id(), "kind": "sender", "essence": essence, "label": label, "enabled": True,
             "rtp_enabled": True, "dest_ip": dest_ip or suggest_multicast(self.used_multicast()),
             "dest_port": int(dest_port), "ttl": ttl, "source_id": new_id(), "flow_id": new_id(),
             "receiver_id": None}
        if essence == "audio":
            d.update(channels=max(1, min(8, int(channels))), encoding=encoding)
        else:
            d.update(anc_rate=anc_rate if anc_rate in RATES else "25", anc_text=anc_text)
        s = Stream(d)
        with self.lock:
            self.streams[s.id] = s
            self._apply(s)
        self._save()
        self.notify("added", s.id)
        return s

    def add_receiver(self, essence, label, *, channels=2):
        assert essence in ESSENCES
        d = {"id": new_id(), "kind": "receiver", "essence": essence, "label": label, "enabled": True,
             "rtp_enabled": True, "multicast_ip": None, "source_ip": None, "port": 5004, "sdp": None,
             "sender_id": None}
        if essence == "audio":
            d.update(channels=max(1, min(8, int(channels))), encoding="L24")
        s = Stream(d)
        with self.lock:
            self.streams[s.id] = s
        self._save()
        self.notify("added", s.id)
        return s

    def update(self, sid, **changes):
        """Change persisted fields and re-apply (used by GUI and IS-05)."""
        with self.lock:
            s = self.streams[sid]
            s.d.update(changes)
            s.touch()
            self._apply(s)
        self._save()
        self.notify("changed", sid)
        return s

    def remove(self, sid):
        with self.lock:
            s = self.streams.pop(sid, None)
            if s:
                self._stop_stream(s)
        self._save()
        self.notify("removed", sid)

    def connect_receiver(self, sid, sdp_text, sender_id=None, enable=True):
        """Point a receiver at a stream described by an SDP. Raises ValueError if incompatible."""
        s = self.streams[sid]
        info = parse_sdp(sdp_text)
        self.check_compatible(s, info)
        changes = {"sdp": sdp_text, "sender_id": sender_id, "multicast_ip": info["dest_ip"],
                   "source_ip": info["source_ip"], "port": info["port"], "enabled": enable}
        if s.essence == "audio":
            changes.update(channels=info["channels"], encoding=info["encoding"].upper(), channel_names=None)
        return self.update(sid, **changes)

    @staticmethod
    def check_compatible(s, info):
        if not info["dest_ip"] or not info["port"]:
            raise ValueError("SDP has no connection address/port")
        if s.essence == "audio":
            if info["media"] != "audio" or (info["encoding"] or "").upper() not in ("L24", "L16"):
                raise ValueError(f"Audio receiver needs L24/L16 audio, SDP has {info['media']} {info['encoding']}")
            if info["rate"] != 48000:
                raise ValueError(f"Only 48 kHz is supported (SDP: {info['rate']} Hz)")
            if not 1 <= info["channels"] <= 8:
                raise ValueError(f"1-8 channels supported (SDP: {info['channels']})")
        else:
            if (info["encoding"] or "").lower() != "smpte291":
                raise ValueError(f"Ancillary receiver needs smpte291, SDP has {info['encoding']}")

    def disconnect_receiver(self, sid):
        return self.update(sid, sdp=None, sender_id=None, multicast_ip=None, source_ip=None)

    def sender_sdp(self, sid):
        s = self.streams[sid]
        ifc = self.iface
        ref = self.ptp.refclk()
        # SDP origin version follows the IS-04 version so it changes whenever the stream does
        ver = int(s.version.replace(":", "")[-12:])
        sess_id = int(s.id.replace("-", "")[:8], 16)
        if s.essence == "audio":
            return build_audio_sdp(sess_id=sess_id, version=ver, src_ip=ifc["ipv4"], name=s.label,
                                   dest_ip=s.dest_ip, port=s.dest_port, channels=s.channels,
                                   encoding=s.encoding, ptp=ref, ttl=s.d.get("ttl", 32),
                                   channel_order=f"SMPTE2110.(U{s.channels:02d})")
        did_sdids = [(0x60, 0x60)] + ([(0x51, 0x01)] if s.d.get("anc_text") else [])
        r = RATES[s.anc_rate]
        return build_anc_sdp(sess_id=sess_id, version=ver, src_ip=ifc["ipv4"], name=s.label,
                             dest_ip=s.dest_ip, port=s.dest_port, did_sdids=did_sdids,
                             rate_num=r.numerator, rate_den=r.denominator, ptp=ref, ttl=s.d.get("ttl", 32))

    def stats(self, s):
        """RtpMonitor snapshot for a running audio stream, else None."""
        return s.mon.snapshot() if s.mon else None

    def stats_text(self, s):
        from .rtpstats import summary
        return summary(self.stats(s), s.kind) if s.mon else ""

    def status_text(self, s):
        r = self.is_running(s)
        if s.error:
            return f"error: {s.error}"
        if r is None:
            if s.kind == "receiver" and not s.d.get("multicast_ip"):
                return "not connected"
            return "disabled"
        if not r:
            return "starting…"
        if s.essence == "anc" and s.kind == "receiver" and s.anc:
            a = s.anc
            if time.time() - a.last_rx > 1.5:
                return "waiting for packets"
            return f"receiving · TC {a.last_tc} · {a.packets} pkts · lost {a.lost}"
        if s.essence == "anc" and s.anc:
            return f"sending · TC {s.anc.last_tc}"
        return "sending" if s.kind == "sender" else "receiving"
