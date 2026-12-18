"""Stream model and the engine tying audio, video, ancillary, PTP and NMOS together.

Video (and the audio that goes with it) is produced by "media sources": one GStreamer worker
process per source (test pattern, file player, screen, webcam) feeding an ST 2110-20/-22 video
sender and an ST 2110-30 audio sender. Those senders are normal streams with `group` set to the
source id, so NMOS, IS-05 and the GUI treat them like any other sender."""
import copy
import logging
import os
import threading
import time
from fractions import Fraction

from . import audio as audio_mod
from .anc import AncReceiver, AncSender, RATES
from .ptp import PtpManager
from .rtpstats import RtpMonitor
from .sdp import build_anc_sdp, build_audio_sdp, build_video_sdp, parse_sdp
from .util import interface_info, ip_interface, new_id, nmos_version, suggest_multicast
from .media import formats as vf

log = logging.getLogger("engine")

ESSENCES = ("audio", "anc", "video")
SOURCE_TYPES = {"test": "Test pattern + tone", "player": "Media player (files)",
                "screen": "Screen capture", "webcam": "Webcam / capture card"}
VIDEO_PT, AUDIO_PT = 96, 97
VIEW_MAX = (1280, 720)       # receivers scale to at most this for on-screen display


def shm_size(w=VIEW_MAX[0], h=VIEW_MAX[1]):
    from .media.worker_shm import HEADER_SIZE
    return HEADER_SIZE + w * h * 4


class MediaGroup:
    """A media source: one worker process feeding the group's video and/or audio sender."""

    def __init__(self, d):
        self.d = d
        self.worker = None
        self.state = {}
        self.started_at = 0
        self.error = ""

    @property
    def id(self):
        return self.d["id"]

    @property
    def label(self):
        return self.d["label"]

    @property
    def source(self):
        return self.d.setdefault("source", {"type": "test"})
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
        self.vstats = None         # video receiver packet counters from its worker: {packets, lost}
        self.worker = None         # video receiver worker
        self.shm = None
        self.fps = 0.0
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

    @property
    def group(self):
        return self.d.get("group")

    def video_format(self):
        """VideoFormat of a video stream (sender: preset id; receiver: from its SDP)."""
        if self.kind == "sender":
            return vf.get_format(self.d.get("format"))
        f = self.d.get("vfmt") or {}
        if not f:
            return None
        return vf.VideoFormat("rx", f["width"], f["height"], Fraction(f["rate_num"], f["rate_den"]), f["depth"])

    def mbps(self):
        """Network bandwidth of this stream in Mbit/s."""
        if self.essence == "video":
            fmt = self.video_format()
            return fmt.mbps(self.d.get("codec", "raw"), self.d.get("bpp", vf.JXS_BPP)) if fmt else 0.0
        if self.essence == "audio":
            bits = 24 if self.d.get("encoding", "L24") == "L24" else 16
            return (self.d.get("channels", 2) * 48 * bits + 54 * 8) * 1000 / 1e6
        return 0.05

    def channel_labels(self):
        n = self.d.get("channels", 2) if self.essence == "audio" else 0
        return self.d.get("channel_names") or [f"CH{i + 1}" for i in range(n)]

    def touch(self):
        self.version = nmos_version()


class Engine:
    def __init__(self, config, pipewire=True, ptp_direct_dir=None):
        self.cfg = config
        self.pipewire = pipewire
        self.audio = audio_mod.AudioEngine() if pipewire else None
        self.ptp = PtpManager(config, direct_dir=ptp_direct_dir)
        self.groups = {}
        for d in config.data.setdefault("media_groups", []):
            g = MediaGroup(d)
            self.groups[g.id] = g
        self._save_timer = None
        self._iface_note = None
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
        """The configured interface, or the bond/bridge holding its IP address if it has none."""
        name = ip_interface(self.cfg["interface"])
        if name != self.cfg["interface"] and name != self._iface_note:
            self._iface_note = name
            log.warning("%s has no IPv4 address; using %s (the bond/bridge it belongs to)",
                        self.cfg["interface"], name)
        return interface_info(name)

    def start(self):
        if self.audio:
            self.audio.start_driver()
            time.sleep(0.3)
        elif self.cfg["ptp"]["mode"] != "off" and self.ptp.direct:
            ok, msg = self.ptp.apply()
            (log.info if ok else log.warning)("PTP: %s", msg)
        with self.lock:
            for s in self.streams.values():
                if not s.group:
                    self._apply(s)
            for g in self.groups.values():
                self._apply_group(g)
        threading.Thread(target=self._monitor, name="engine-monitor", daemon=True).start()

    def shutdown(self):
        self._stop.set()
        with self.lock:
            for s in self.streams.values():
                self._stop_stream(s)
            for g in self.groups.values():
                self._stop_group(g)
        if self.audio:
            self.audio.shutdown()
        self.ptp.shutdown()

    def notify(self, event, sid=None):
        for cb in list(self.listeners):
            try:
                cb(event, sid)
            except Exception:  # noqa: BLE001
                log.exception("listener failed")

    def _save(self):
        with self.lock:
            self.cfg.data["streams"] = [s.d for s in self.streams.values()]
            self.cfg.data["media_groups"] = [g.d for g in self.groups.values()]
        self.cfg.save()

    def _save_soon(self, delay=3.0):
        """Coalesce frequent changes (player queue position) into one write."""
        if self._save_timer and self._save_timer.is_alive():
            return
        self._save_timer = threading.Timer(delay, self._save)
        self._save_timer.daemon = True
        self._save_timer.start()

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
                if self.audio and self.audio.driver and not self.audio.driver.alive():
                    log.warning("PipeWire driver exited; restarting")
                    self.audio.start_driver()
                for s in self.streams.values():
                    if s.group:
                        continue
                    if s.essence in ("audio", "video") and self.is_running(s) is False and self._should_run(s) \
                            and time.time() - s.started_at > 5:
                        if s.essence == "audio":
                            s.error = " / ".join(self.audio.stream_log(s.id)[-2:]) or "process exited"
                        else:
                            s.error = (s.worker.last_error() if s.worker else "") or "process exited"
                        log.warning("stream %s exited (%s); restarting", s.label, s.error)
                        self._apply(s, keep_error=True)
                for g in self.groups.values():
                    if g.worker and not g.worker.alive() and time.time() - g.started_at > 5:
                        g.error = g.worker.last_error() or "worker exited"
                        log.warning("media source %s exited (%s); restarting", g.label, g.error)
                        self._apply_group(g, keep_error=True)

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
        if s.group:
            g = self.groups.get(s.group)
            return bool(g and g.worker and g.worker.alive())
        if s.essence == "video":
            return bool(s.worker and s.worker.alive())
        if s.essence == "audio":
            return self.audio.stream_alive(s.id) if self.audio else False
        return s.anc is not None

    def _stop_stream(self, s):
        if s.mon:
            s.mon.stop()
            s.mon = None
        if s.worker:
            s.worker.stop()
            s.worker = None
            s.vstats = None
        if s.essence == "audio" and self.audio and not s.group:
            self.audio.stop_stream(s.id)
        if s.anc:
            s.anc.stop()
            s.anc = None

    def _apply(self, s, keep_error=False):
        """(Re)start or stop the stream to match its config."""
        if s.group:
            g = self.groups.get(s.group)
            if g:
                self._apply_group(g)
            return
        self._stop_stream(s)
        if not keep_error:
            s.error = ""
        if not self._should_run(s):
            return
        ifc = self.iface
        s.started_at = time.time()
        try:
            if s.essence in ("audio", "video") and not self.audio and s.essence == "audio":
                raise RuntimeError("audio streams need PipeWire (not available in server mode)")
            if s.essence == "video":
                if s.kind == "sender":
                    raise RuntimeError("video senders belong to a media source")
                self._start_video_receiver(s, ifc)
            elif s.essence == "audio" and s.kind == "sender":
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

    def _start_video_receiver(self, s, ifc):
        from multiprocessing import shared_memory
        from .media.proc import WorkerProc
        fmt = s.video_format()
        if not fmt:
            raise RuntimeError("no video format (connect it with an SDP)")
        if s.d.get("codec", "raw") != "raw" and not vf.available("jxs"):
            raise RuntimeError(vf.why_unavailable("jxs"))
        if not vf.available("raw"):
            raise RuntimeError(vf.why_unavailable("raw"))
        if s.shm is None:
            name = f"st2110-{s.id[:8]}-{os.getpid()}"
            try:
                old = shared_memory.SharedMemory(name=name, create=False, track=False)
                old.close()
                old.unlink()
            except FileNotFoundError:
                pass
            s.shm = shared_memory.SharedMemory(name=name, create=True, size=shm_size(), track=False)
        cfg = {"role": "recv", "ifname": ifc["name"], "ifaddr": ifc["ipv4"], "shm_name": s.shm.name,
               "max_w": VIEW_MAX[0], "max_h": VIEW_MAX[1],
               "video": {"format": self._fmt_dict(fmt), "codec": s.d.get("codec", "raw"),
                         "group": s.multicast_ip, "port": s.port, "source": s.d.get("source_ip"),
                         "payload": s.d.get("payload", VIDEO_PT)}}

        def on_event(ev, s=s):
            if ev.get("ev") == "stats":
                s.fps = ev.get("fps", 0.0)
                if "packets" in ev:
                    s.vstats = {"packets": ev["packets"], "lost": ev.get("lost", 0)}
        s.worker = WorkerProc(cfg, on_event, name=f"rx-{s.label}")

    @staticmethod
    def _fmt_dict(fmt):
        return {"width": fmt.width, "height": fmt.height, "rate_num": fmt.rate.numerator,
                "rate_den": fmt.rate.denominator, "depth": fmt.depth}

    def release_shm(self, s):
        if s.shm:
            try:
                s.shm.close()
                s.shm.unlink()
            except (FileNotFoundError, BufferError):
                pass
            s.shm = None

    # ------------------------------------------------------------ media sources (groups)
    def group_streams(self, g):
        """(video_stream, audio_stream) of a media source; either may be None."""
        v = a = None
        for s in self.streams.values():
            if s.group == g.id:
                if s.essence == "video":
                    v = s
                elif s.essence == "audio":
                    a = s
        return v, a

    def _stop_group(self, g):
        if g.worker:
            g.worker.stop()
            g.worker = None

    def _apply_group(self, g, keep_error=False):
        from .media.proc import WorkerProc, tai_offset_ns
        self._stop_group(g)
        if not keep_error:
            g.error = ""
        v, a = self.group_streams(g)
        v = v if v and self._should_run(v) else None
        a = a if a and self._should_run(a) else None
        if not g.d.get("enabled", True) or not (v or a):
            g.state = {}
            return
        ifc = self.iface
        src = copy.deepcopy(g.source)
        st = g.state
        if st.get("queue") is not None and src.get("type") == "player":
            src["autoplay"] = st.get("state") == "playing" or src.get("autoplay", True)
            if st.get("state") in ("playing", "paused") and st.get("index") is not None:
                # restarted (e.g. format change): carry on from the same point, not the start
                src["index"] = st["index"]
                src["resume_at"] = float(st.get("position") or 0)
        src.setdefault("label", g.label)
        cfg = {"role": "send", "id": g.id, "ifname": ifc["name"], "ifaddr": ifc["ipv4"],
               "tai_offset_ns": tai_offset_ns(), "source": src}
        problem = ""
        if v:
            fmt = v.video_format()
            codec = v.d.get("codec", "raw")
            if codec != "raw" and not vf.available("jxs"):
                problem = vf.why_unavailable("jxs")
            cfg["video"] = {"format": self._fmt_dict(fmt), "codec": codec, "bpp": v.d.get("bpp", vf.JXS_BPP),
                            "dest": v.dest_ip, "port": v.dest_port, "payload": VIDEO_PT,
                            "ttl": v.d.get("ttl", 32), "pacing_mbps": round(v.mbps() * 1.05, 1)}
        if a:
            cfg["audio"] = {"channels": a.channels, "encoding": a.d.get("encoding", "L24"), "dest": a.dest_ip,
                            "port": a.dest_port, "payload": AUDIO_PT, "ttl": a.d.get("ttl", 32)}
        if not vf.available("core"):
            problem = vf.why_unavailable("core")
        elif src.get("type") == "player" and not vf.available("file"):
            problem = vf.why_unavailable("file")
        elif src.get("type") in ("screen", "webcam") and not vf.available(src["type"]):
            problem = vf.why_unavailable(src["type"])
        if problem:
            g.error = problem
            return
        g.started_at = time.time()

        def on_event(ev, g=g):
            kind = ev.get("ev")
            if kind == "state":
                g.state = ev
            if kind == "state" and g.source.get("type") == "player":
                srcd = g.source
                changed = (srcd.get("queue") != ev.get("queue") or srcd.get("index") != ev.get("index")
                           or srcd.get("repeat") != ev.get("repeat") or srcd.get("shuffle") != ev.get("shuffle")
                           or srcd.get("autoplay_folder", True) != ev.get("autoplay_folder", True))
                srcd.update(queue=ev.get("queue", []), index=ev.get("index", 0), repeat=ev.get("repeat", "all"),
                            shuffle=bool(ev.get("shuffle")), autoplay_folder=bool(ev.get("autoplay_folder", True)))
                if changed:
                    self._save_soon()
            if kind == "ready":
                g.error = ""
            elif kind == "error":
                g.error = ev.get("msg", "")
            self.notify("player", g.id)
        g.state = {}
        g.worker = WorkerProc(cfg, on_event, name=f"src-{g.label}")

    def add_media_source(self, label, source, *, video=None, audio=None):
        """Create a media source with its senders.
        source: {"type": test|player|screen|webcam, "device": "/dev/video0", "queue": [...]}
        video: {"format": preset id, "codec": raw|jxsv, "bpp": 3.0, "dest_ip", "dest_port"} or None
        audio: {"channels": 2, "encoding": "L24", "dest_ip", "dest_port"} or None"""
        if source.get("type") not in SOURCE_TYPES:
            raise ValueError(f"unknown source type {source.get('type')}")
        if not (video or audio):
            raise ValueError("a media source needs video, audio or both")
        gid = new_id()
        src = {"type": source["type"]}
        if src["type"] == "webcam":
            src["device"] = source.get("device") or "/dev/video0"
        if src["type"] in ("screen", "webcam") and source.get("audio_from") in ("computer", "mic", "none"):
            src["audio_from"] = source["audio_from"]
        if src["type"] == "player":
            src.update(queue=list(source.get("queue", [])), index=0, repeat=source.get("repeat", "all"),
                       shuffle=bool(source.get("shuffle", False)),
                       autoplay_folder=bool(source.get("autoplay_folder", True)))
        g = MediaGroup({"id": gid, "label": label, "enabled": True, "source": src})
        with self.lock:
            self.groups[gid] = g
            if video:
                fid = video.get("format") if video.get("format") in vf.BY_ID else vf.DEFAULT_FORMAT
                codec = video.get("codec", "raw") if video.get("codec") in ("raw", "jxsv") else "raw"
                d = self._sender_dict("video", f"{label} video", video, ttl=video.get("ttl", 32))
                d.update(group=gid, format=fid, codec=codec, bpp=float(video.get("bpp", vf.JXS_BPP)))
                self.streams[d["id"]] = Stream(d)
            if audio:
                d = self._sender_dict("audio", f"{label} audio", audio, ttl=audio.get("ttl", 32))
                d.update(group=gid, channels=max(1, min(8, int(audio.get("channels", 2)))),
                         encoding=audio.get("encoding", "L24") if audio.get("encoding") in ("L24", "L16") else "L24")
                self.streams[d["id"]] = Stream(d)
            self._apply_group(g)
        self._save()
        self.notify("added", gid)
        return g

    def _sender_dict(self, essence, label, opts, ttl=32):
        return {"id": new_id(), "kind": "sender", "essence": essence, "label": label, "enabled": True,
                "rtp_enabled": True,
                "dest_ip": opts.get("dest_ip") or suggest_multicast(self.used_multicast()),
                "dest_port": int(opts.get("dest_port") or 5004), "ttl": ttl, "source_id": new_id(),
                "flow_id": new_id(), "receiver_id": None}

    def update_group(self, gid, **changes):
        """Change a media source: label, enabled, source (type/device); restarts its worker."""
        with self.lock:
            g = self.groups[gid]
            if "label" in changes:
                g.d["label"] = changes["label"]
            if "enabled" in changes:
                g.d["enabled"] = bool(changes["enabled"])
            if "source" in changes:
                new = dict(changes["source"])
                if new.get("type") not in SOURCE_TYPES:
                    raise ValueError("unknown source type")
                keep = {k: g.source.get(k) for k in ("queue", "index", "repeat", "shuffle", "autoplay_folder")
                        if k in g.source}
                if new["type"] == "player":
                    new = {**keep, **new}
                    new.setdefault("queue", [])
                elif new["type"] == g.source.get("type"):
                    # same capture source edited: keep what the edit didn't mention (e.g. the camera)
                    new = {**{k: g.source[k] for k in ("device", "audio_from") if k in g.source}, **new}
                g.d["source"] = new
            for s in self.group_streams(g):
                if s:
                    s.touch()
            self._apply_group(g)
        self._save()
        self.notify("changed", gid)
        return g

    def remove_group(self, gid):
        with self.lock:
            g = self.groups.pop(gid, None)
            if not g:
                return
            self._stop_group(g)
            for sid in [s.id for s in self.streams.values() if s.group == gid]:
                self.streams.pop(sid)
        self._save()
        self.notify("removed", gid)

    def player_command(self, gid, cmd):
        """Send a player command (play/pause/stop/next/prev/seek/load/enqueue/jump/remove/clear/mode)."""
        g = self.groups.get(gid)
        if not g:
            raise KeyError(gid)
        if g.source.get("type") != "player":
            raise ValueError("this media source is not a player")
        if not (g.worker and g.worker.alive()):
            # not running (disabled/no senders): edit the stored queue so it plays when started
            src = g.source
            c = cmd.get("cmd")
            if c == "load":
                src["queue"], src["index"] = list(cmd.get("items", [])), int(cmd.get("index", 0))
            elif c == "enqueue":
                src.setdefault("queue", []).extend(cmd.get("items", []))
            elif c == "clear":
                src["queue"], src["index"] = [], 0
            elif c == "remove":
                i = int(cmd.get("index", -1))
                if 0 <= i < len(src.get("queue", [])):
                    src["queue"].pop(i)
            elif c == "mode":
                for k in ("repeat", "shuffle", "autoplay_folder"):
                    if k in cmd:
                        src[k] = cmd[k]
            self._save()
            self.notify("player", gid)
            return False
        return g.worker.send(cmd)

    def player_state(self, g):
        st = dict(g.state) if g.worker and g.worker.alive() else {}
        src = g.source
        st.setdefault("state", "stopped" if g.d.get("enabled", True) else "disabled")
        st.setdefault("queue", src.get("queue", []))
        st.setdefault("index", src.get("index", 0))
        st.setdefault("repeat", src.get("repeat", "all"))
        st.setdefault("shuffle", bool(src.get("shuffle", False)))
        st.setdefault("autoplay_folder", bool(src.get("autoplay_folder", True)))
        st.setdefault("title", "")
        st.setdefault("position", 0)
        st.setdefault("duration", 0)
        st["error"] = g.error
        return st

    def group_status_text(self, g):
        if g.error:
            return f"error: {g.error}"
        if not g.d.get("enabled", True):
            return "disabled"
        if not g.worker:
            return "stopped"
        if not g.worker.alive():
            return "starting…"
        st = g.state
        if g.source.get("type") == "player":
            if st.get("state") == "playing":
                return f"playing · {st.get('title', '')}"
            return st.get("state", "starting…")
        return "sending"

    # ------------------------------------------------------------ bandwidth
    def used_mbps(self, exclude=()):
        """Bandwidth of the running senders (what this node puts on the wire)."""
        return sum(s.mbps() for s in self.streams.values()
                   if s.kind == "sender" and s.id not in exclude and self._should_run(s)
                   and (not s.group or self.groups.get(s.group) and self.groups[s.group].d.get("enabled", True)))

    def link_mbps(self):
        return vf.link_mbps(self.cfg["interface"])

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
        elif essence == "video":
            d.update(codec="raw", vfmt=None, payload=VIDEO_PT)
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
        """Remove a stream. A media source's sender removes the whole source."""
        s = self.streams.get(sid)
        if s and s.group:
            return self.remove_group(s.group)
        with self.lock:
            s = self.streams.pop(sid, None)
            if s:
                self._stop_stream(s)
                self.release_shm(s)
        self._save()
        self.notify("removed", sid)

    def connect_receiver(self, sid, sdp_text, sender_id=None, enable=True):
        """Point a receiver at a stream described by an SDP. Raises ValueError if incompatible."""
        s = self.streams[sid]
        info = parse_sdp(sdp_text)
        self.check_compatible(s, info)
        changes = {"sdp": sdp_text, "sender_id": sender_id, "multicast_ip": info["dest_ip"],
                   "source_ip": info["source_ip"], "port": info["port"], "enabled": enable}
        changes.update(self.sdp_changes(s, info))
        return self.update(sid, **changes)

    @staticmethod
    def sdp_changes(s, info):
        """Essence-specific receiver settings taken from a parsed SDP."""
        if s.essence == "audio":
            return {"channels": info["channels"], "encoding": (info["encoding"] or "L24").upper(),
                    "channel_names": None}
        if s.essence == "video":
            fmt = vf.format_from_sdp(info)
            return {"vfmt": Engine._fmt_dict(fmt), "codec": "raw" if (info["encoding"] or "").lower() == "raw" else "jxsv",
                    "payload": info.get("payload") or VIDEO_PT}
        return {}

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
        elif s.essence == "video":
            enc = (info["encoding"] or "").lower()
            if info["media"] != "video" or enc not in ("raw", "jxsv"):
                raise ValueError(f"Video receiver needs raw (2110-20) or jxsv (2110-22), SDP has {info['media']} {enc}")
            if enc == "jxsv" and not vf.available("jxs"):
                raise ValueError(vf.why_unavailable("jxs"))
            vf.format_from_sdp(info)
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
        if s.essence == "video":
            return build_video_sdp(sess_id=sess_id, version=ver, src_ip=ifc["ipv4"], name=s.label,
                                   dest_ip=s.dest_ip, port=s.dest_port, fmt=s.video_format(),
                                   codec=s.d.get("codec", "raw"), payload=VIDEO_PT, ptp=ref,
                                   ttl=s.d.get("ttl", 32), jxs_bpp=s.d.get("bpp", vf.JXS_BPP))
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

    def stats_text(self, s, loss=True):
        from .rtpstats import summary
        return summary(self.stats(s), s.kind, loss=loss) if s.mon else ""

    def loss(self, s):
        """(packets, lost) seen for a stream since it (re)started, or None if not measured."""
        if s.mon:
            snap = s.mon.snapshot()
            return (snap["packets"], snap["lost"]) if snap else None
        if s.vstats and s.worker:
            return s.vstats["packets"], s.vstats["lost"]
        return None

    def status_text(self, s):
        if s.group:
            g = self.groups.get(s.group)
            if not self._should_run(s):
                return "disabled"
            return self.group_status_text(g) if g else "orphaned"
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
        if s.essence == "video" and s.kind == "receiver":
            return f"receiving · {s.fps:.1f} fps" if s.fps > 0.5 else "waiting for video"
        return "sending" if s.kind == "sender" else "receiving"
