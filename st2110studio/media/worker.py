"""GStreamer media worker: one process per media source (sender group) or video receiver.

Run as `python3 -m st2110studio.media.worker`. The first stdin line is the JSON config; later
lines are JSON commands. Events go to stdout as JSON lines; logs go to stderr.

Send role
    source pipeline (test pattern | player | screen | webcam)
        -> intervideosink / interaudiosink
    output pipeline (always running, PTP/TAI-aligned):
        intervideosrc -> ST 2110-20 (RFC 4175) or -22 (JPEG XS) -> udpsink
        interaudiosrc -> ST 2110-30 (L24/L16, 1 ms)              -> udpsink
    Splitting them means the player can pause, seek and change tracks while the network
    streams keep running (black/silence in between), as receivers expect.

Receive role (video)
    udpsrc -> depayload (-> JPEG XS decode) -> scale -> BGRx -> shared memory for the GUI.
"""
import json
import logging
import os
import random
import socket
import sys
import time
from fractions import Fraction

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402

from .library import media_kind  # noqa: E402
from .formats import JXS_DEC, JXS_DEPAY, JXS_ENC, JXS_PAY, first_available  # noqa: E402
from .worker_shm import HEADER as SHM_HEADER  # noqa: E402

log = logging.getLogger("worker")
SO_MAX_PACING_RATE = 47


def emit(**ev):
    sys.stdout.write(json.dumps(ev) + "\n")
    sys.stdout.flush()


def tai_now_ns(tai_offset_ns):
    return time.clock_gettime_ns(time.CLOCK_REALTIME) + tai_offset_ns


# ======================================================================== helpers
def make_udp_socket(ifaddr, ttl, pacing_mbps=None, dscp=34):
    """UDP socket for a multicast sender; paced by the kernel when the fq qdisc is in use."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, int(ttl))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, dscp << 2)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024 * 1024)
    except OSError:
        pass
    if ifaddr:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ifaddr))
        s.bind((ifaddr, 0))
    if pacing_mbps:
        try:
            s.setsockopt(socket.SOL_SOCKET, SO_MAX_PACING_RATE, int(pacing_mbps * 1e6 / 8))
        except OSError:
            pass
    return s


def udpsink(name, sock, host, port):
    gsock = Gio.Socket.new_from_fd(os.dup(sock.fileno()))
    sink = Gst.ElementFactory.make("udpsink", name)
    sink.set_property("socket", gsock)
    sink.set_property("close-socket", True)
    sink.set_property("host", host)
    sink.set_property("port", int(port))
    sink.set_property("sync", True)
    sink.set_property("async", False)
    sink.set_property("qos", False)
    return sink


def internal_video_caps(fmt):
    """Caps on the inter link: fixed size/rate so the source side and output side always agree."""
    pixfmt = "I422_10LE" if fmt["depth"] > 8 else "UYVY"
    return (f"video/x-raw,format={pixfmt},width={fmt['width']},height={fmt['height']},"
            f"framerate={fmt['rate_num']}/{fmt['rate_den']},pixel-aspect-ratio=1/1,"
            f"interlace-mode=progressive,colorimetry=bt709")


AUDIO_FROM = ("computer", "mic", "none")   # audio for screen/webcam sources


def internal_audio_caps(channels):
    return f"audio/x-raw,format=S32LE,rate=48000,channels={int(channels)},layout=interleaved{_mask(channels)}"


def _mask(channels):
    """GStreamer needs a channel layout for more than 2 channels; ST 2110-30 channels are unpositioned."""
    return ",channel-mask=(bitmask)0x0" if int(channels) > 2 else ""


def scale_to_frame(fmt):
    """Element chain that letterboxes any input into the stream's frame."""
    return (f"videoconvert ! videoscale add-borders=true ! videorate ! {internal_video_caps(fmt)}")


def realtime_clock():
    clk = Gst.SystemClock.obtain()
    clk.set_property("clock-type", Gst.ClockType.REALTIME)
    return clk


# ======================================================================== send role
class Sender:
    def __init__(self, cfg, loop):
        self.cfg = cfg
        self.loop = loop
        self.id = cfg["id"]
        self.vchan = f"v-{self.id}"
        self.achan = f"a-{self.id}"
        self.clock = realtime_clock()
        self.out = None
        self.src = None
        self.socks = []
        self.src_type = cfg["source"]["type"]
        # player state
        p = cfg["source"]
        self.queue = list(p.get("queue", []))
        self.index = int(p.get("index", 0))
        self.repeat = p.get("repeat", "all")       # all | one | off
        self.shuffle = bool(p.get("shuffle", False))
        self.autoplay = bool(p.get("autoplay_folder", True))   # past the queue's end: next file in the folder
        self.state = "stopped"
        self.position = 0.0
        self.duration = 0.0
        self.title = ""
        self.frames = 0
        self._pending_next = None
        self.gen = 0               # bumps on every track change; errors from older tracks are ignored
        self._err_gen = -1
        self.fail_streak = 0

    # ------------------------------------------------------------------ output
    def build_output(self):
        cfg = self.cfg
        v, a = cfg.get("video"), cfg.get("audio")
        parts = []
        if v:
            fmt = v["format"]
            if v["codec"] == "raw":
                outfmt = "UYVP" if fmt["depth"] > 8 else "UYVY"
                enc = f"videoconvert ! video/x-raw,format={outfmt} ! rtpvrawpay name=vpay pt={v['payload']} mtu=1428"
            else:
                encname, payname = first_available(JXS_ENC), first_available(JXS_PAY)
                if not (encname and payname):
                    raise RuntimeError("JPEG XS (ST 2110-22) is not available in this GStreamer")
                enc = (f"videoconvert ! video/x-raw,format=I422_10LE ! {encname} name=jxsenc ! "
                       f"{payname} name=vpay pt={v['payload']} mtu=1428")
            parts.append(f"intervideosrc channel={self.vchan} timeout=18446744073709551615 ! "
                         f"{internal_video_caps(fmt)} ! queue max-size-buffers=2 ! {enc} ! "
                         f"queue max-size-buffers=0 max-size-bytes=0 max-size-time=200000000 ! vsink.")
        if a:
            enc_fmt = "S24BE" if a.get("encoding", "L24") == "L24" else "S16BE"
            pay = "rtpL24pay" if enc_fmt == "S24BE" else "rtpL16pay"
            parts.append(f"interaudiosrc channel={self.achan} period-time=1000000 buffer-time=40000000 ! "
                         f"{internal_audio_caps(a['channels'])} ! audioconvert ! "
                         f"audio/x-raw,format={enc_fmt},rate=48000,channels={a['channels']}{_mask(a['channels'])} ! "
                         f"{pay} name=apay pt={a['payload']} min-ptime=1000000 max-ptime=1000000 ! asink.")
        desc = " ".join(parts)
        log.info("output pipeline: %s", desc)
        # udpsinks are made in Python (custom sockets), then linked by name
        bin_ = Gst.parse_launch(desc.replace(" ! vsink.", " ! fakesink name=vsink_placeholder")
                                .replace(" ! asink.", " ! fakesink name=asink_placeholder"))
        for key, conf in (("v", v), ("a", a)):
            if not conf:
                continue
            ph = bin_.get_by_name(f"{key}sink_placeholder")
            upstream = ph.get_static_pad("sink").get_peer().get_parent_element()
            upstream.unlink(ph)
            bin_.remove(ph)
            pacing = conf.get("pacing_mbps") if key == "v" else None
            # DSCP: AF41 for video, EF for audio (as ST 2110 networks usually class them)
            sock = make_udp_socket(cfg["ifaddr"], conf.get("ttl", 32), pacing, dscp=34 if key == "v" else 46)
            self.socks.append(sock)
            if key == "v" and pacing and float(pacing) <= float(conf.get("pace_max_mbps", 300)):
                # Video goes out through a paced sender (see _send_frame), not one burst a frame.
                # Faster streams need gigabit+ links anyway, and Python couldn't keep up with them.
                sink = Gst.ElementFactory.make("appsink", "vapp")
                for prop, val in (("emit-signals", True), ("sync", True), ("buffer-list", True),
                                  ("max-buffers", 4), ("drop", False), ("async", False)):
                    sink.set_property(prop, val)
                peak_bps = float(pacing or 100) * 1e6 * float(conf.get("burst_factor", 1.4))
                self._pace = {"sock": sock, "addr": (conf["dest"], int(conf["port"])),
                              "ns_per_byte": 8e9 / peak_bps, "next": 0}
                sink.connect("new-sample", self._send_frame)
            else:
                sink = udpsink(f"{key}udp", sock, conf["dest"], conf["port"])
            bin_.add(sink)
            upstream.link(sink)
        if v and v["codec"] != "raw":
            enc = bin_.get_by_name("jxsenc")
            for prop, val in (("bits-per-pixel-numerator", int(v.get("bpp", 3) * 100)),
                              ("bits-per-pixel-denominator", 100)):
                try:
                    enc.set_property(prop, val)
                except TypeError:
                    pass
        self.out = bin_
        self.out.use_clock(self.clock)
        self.out.set_start_time(Gst.CLOCK_TIME_NONE)

        # Align: base time chosen so TAI(base) is on a frame boundary; RTP timestamps then equal
        # TAI x clock-rate (ST 2110-10 / mediaclk:direct=0).
        taioff = int(cfg.get("tai_offset_ns", 37_000_000_000))
        rate = Fraction(v["format"]["rate_num"], v["format"]["rate_den"]) if v else Fraction(1000)
        # Base time = the last frame boundary in the past: running time then never goes negative
        # (a future base time makes live sources emit wrapped timestamps).
        frame_ns = Fraction(rate.denominator * 1_000_000_000, rate.numerator)
        k = int(Fraction(tai_now_ns(taioff)) // frame_ns)
        tai_base = int(k * frame_ns)
        self.out.set_base_time(tai_base - taioff)
        # Packets leave one inter-element period after their running time; stamp them for the
        # moment they go out, so receivers see them on time (file/test sources have no capture time).
        lead = int(frame_ns) if v else 40_000_000
        lead = int(cfg.get("ts_lead_ns", lead))
        if v:
            self.align_payloader(self.out.get_by_name("vpay"), 90000, tai_base + lead)
        if a:
            self.align_payloader(self.out.get_by_name("apay"), 48000, tai_base + lead)
        self._watch(self.out, "output")

    def _send_frame(self, appsink):
        """Send RTP packets at a steady peak rate (~1.4x the stream's average) instead of a burst.

        Sent as one burst, a frame leaves faster than a 100 Mbit/s receiver port can drain it and
        the switch drops the overflow (seen as ~40% loss at 480x270 on 100 Mbit/s links). Kernel
        pacing (SO_MAX_PACING_RATE) needs the fq qdisc, which most hosts don't run, so pace here:
        a leaky bucket, independent of how the payloader groups packets into buffer lists."""
        sample = appsink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        bl = sample.get_buffer_list()
        bufs = [bl.get(i) for i in range(bl.length())] if bl is not None else [sample.get_buffer()]
        pace = self._pace
        sock, addr, ns_per_byte = pace["sock"], pace["addr"], pace["ns_per_byte"]
        for buf in bufs:
            now = time.perf_counter_ns()
            # don't bank more than 2 ms of credit after an idle gap (that would be a burst again)
            nxt = max(pace["next"], now - 2_000_000)
            if nxt - now > 200_000:          # sleep only when it's worth it; else send now
                time.sleep((nxt - now) / 1e9)
            ok, info = buf.map(Gst.MapFlags.READ)
            if not ok:
                continue
            try:
                sock.sendto(info.data, addr)
                nxt += int((len(info.data) + 46) * ns_per_byte)     # + IP/UDP/Ethernet overhead
            except OSError:
                pass
            finally:
                buf.unmap(info)
            pace["next"] = nxt
        return Gst.FlowReturn.OK

    @staticmethod
    def align_payloader(pay, rate, tai_base):
        """RTP timestamp = timestamp-offset + running_time x rate, and running time 0 is TAI
        `tai_base`, so this offset makes RTP timestamps = TAI x clock-rate (mod 2^32)."""
        pay.set_property("timestamp-offset", (tai_base * rate // Gst.SECOND) & 0xFFFFFFFF)

    # ------------------------------------------------------------------ sources
    def _sink_bins(self):
        v, a = self.cfg.get("video"), self.cfg.get("audio")
        vs = (f"{scale_to_frame(v['format'])} ! intervideosink channel={self.vchan} sync=true"
              if v else "fakesink sync=true")
        as_ = (f"audioconvert ! audioresample ! {internal_audio_caps(a['channels'])} ! "
               f"interaudiosink channel={self.achan} sync=true" if a else "fakesink sync=true")
        return vs, as_

    def build_source(self):
        t = self.src_type
        vs, as_ = self._sink_bins()
        src = self.cfg["source"]
        label = src.get("label", "")
        if t == "test":
            ov = f'timeoverlay halignment=right valignment=bottom font-desc="Sans 24" ! textoverlay text="{label}" valignment=top font-desc="Sans 24" ! '
            desc = (f"videotestsrc is-live=true pattern=smpte ! {ov}{vs}  "
                    f"audiotestsrc is-live=true wave=sine freq=1000 volume=0.125 ! {as_}")
            if not self.cfg.get("video"):
                desc = f"audiotestsrc is-live=true wave=sine freq=1000 volume=0.125 ! {as_}"
            elif not self.cfg.get("audio"):
                desc = f"videotestsrc is-live=true pattern=smpte ! {ov}{vs}"
            self.src = Gst.parse_launch(desc)
        elif t == "webcam":
            dev = src.get("device", "/dev/video0")
            self.src = Gst.parse_launch(f"v4l2src device={dev} ! decodebin ! {vs}{self._capture_audio(as_)}")
        elif t == "screen":
            fd, node = self.portal_screencast()
            self.src = Gst.parse_launch(f"pipewiresrc fd={fd} path={node} do-timestamp=true keepalive-time=500 "
                                        f"always-copy=true ! {vs}{self._capture_audio(as_)}")
        elif t == "player":
            self.src = Gst.ElementFactory.make("playbin3", "player")
            self.src.set_property("video-sink", Gst.parse_bin_from_description(vs, True))
            self.src.set_property("audio-sink", Gst.parse_bin_from_description(as_, True))
            # no subtitles; video only if this source sends video
            flags = 0x1 | 0x2 | 0x10 | 0x200   # video | audio | soft-volume | deinterlace
            if not self.cfg.get("video"):
                flags &= ~0x1
            self.src.set_property("flags", flags)
            self.src.connect("about-to-finish", self._about_to_finish)
        else:
            raise RuntimeError(f"unknown source type {t}")
        self.src.use_clock(self.clock)
        self._watch(self.src, "source")

    def _capture_audio(self, as_):
        """Extra pipeline branch for a screen/webcam source's audio, per source["audio_from"]:
        "computer" = everything this computer plays (the default output's monitor),
        "mic" = the default input, "none" = silence. Default: computer for screen, none for webcam."""
        if not self.cfg.get("audio"):
            return ""
        src = self.cfg["source"]
        how = src.get("audio_from") or ("computer" if self.src_type == "screen" else "none")
        if how not in AUDIO_FROM or how == "none":
            return ""
        device = "@DEFAULT_MONITOR@" if how == "computer" else "@DEFAULT_SOURCE@"
        name = (src.get("label") or "media source").replace('"', "")
        return (f'  pulsesrc device={device} client-name="ST2110 Studio: {name}" do-timestamp=true '
                f'buffer-time=40000 latency-time=10000 ! queue max-size-time=200000000 leaky=downstream ! {as_}')

    # ------------------------------------------------------------------ Wayland screencast portal
    def portal_screencast(self):
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        sender = bus.get_unique_name()[1:].replace(".", "_")
        portal = "org.freedesktop.portal.Desktop"
        path = "/org/freedesktop/portal/desktop"
        iface = "org.freedesktop.portal.ScreenCast"

        def request(method, args_fmt, args, token):
            req_path = f"{path}/request/{sender}/{token}"
            result = {}
            ctx = GLib.MainContext.default()

            def on_response(_c, _s, _p, _i, _sig, params):
                code, res = params.unpack()
                result["code"], result["res"] = code, res
            sub = bus.signal_subscribe(portal, "org.freedesktop.portal.Request", "Response", req_path, None,
                                       Gio.DBusSignalFlags.NO_MATCH_RULE, on_response)
            bus.call_sync(portal, path, iface, method, GLib.Variant(args_fmt, args), None,
                          Gio.DBusCallFlags.NONE, -1, None)
            deadline = time.time() + 120
            while "code" not in result and time.time() < deadline:
                ctx.iteration(True)
            bus.signal_unsubscribe(sub)
            if result.get("code") != 0:
                raise RuntimeError("Screen sharing was cancelled or refused")
            return result["res"]

        tok = f"st2110_{random.randint(0, 1 << 30)}"
        res = request("CreateSession", "(a{sv})", ({"handle_token": GLib.Variant("s", tok + "a"),
                                                     "session_handle_token": GLib.Variant("s", tok + "s")},), tok + "a")
        session = res["session_handle"]
        request("SelectSources", "(oa{sv})", (session, {"handle_token": GLib.Variant("s", tok + "b"),
                                                       "types": GLib.Variant("u", 3), "multiple": GLib.Variant("b", False),
                                                       "cursor_mode": GLib.Variant("u", 2)}), tok + "b")
        res = request("Start", "(osa{sv})", (session, "", {"handle_token": GLib.Variant("s", tok + "c")}), tok + "c")
        node = res["streams"][0][0]
        ret, fdlist = bus.call_with_unix_fd_list_sync(portal, path, iface, "OpenPipeWireRemote",
                                                      GLib.Variant("(oa{sv})", (session, {})), None,
                                                      Gio.DBusCallFlags.NONE, -1, None, None)
        fd = fdlist.get(ret.unpack()[0])
        self._portal_session = session
        log.info("screencast: node %s fd %s", node, fd)
        return fd, node

    # ------------------------------------------------------------------ bus
    def _watch(self, pipe, name):
        bus = pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message, name)

    def _on_message(self, bus, msg, name):
        t = msg.type
        if t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            log.error("%s error: %s (%s)", name, err.message, dbg)
            if name == "source" and self.src_type == "player":
                if self._err_gen == self.gen:          # already handling this track's failure
                    return
                if self._pending_next is not None:
                    # the gapless pre-roll of the next track failed, not the one playing
                    self.index, self._pending_next = self._pending_next, None
                    self._update_title()
                self._err_gen = self.gen
                self.fail_streak += 1
                emit(ev="error", msg=f"{self.title or 'file'}: {err.message}")
                GLib.idle_add(self._skip_after_error, self.gen)
            else:
                emit(ev="error", msg=f"{name}: {err.message}", fatal=True)
                self.loop.quit()
        elif t == Gst.MessageType.EOS and name == "source" and self.src_type == "player":
            GLib.idle_add(self._on_eos)
        elif t == Gst.MessageType.STREAM_START and name == "source" and self.src_type == "player":
            if self._pending_next is not None:
                self.index = self._pending_next
                self._pending_next = None
                self.gen += 1
            self._update_title()
        elif (t == Gst.MessageType.ASYNC_DONE and name == "source" and self.src_type == "player"
              and self._err_gen != self.gen):
            self.fail_streak = 0

    # ------------------------------------------------------------------ player logic
    def _next_index(self, step=1, auto=False):
        n = len(self.queue)
        if not n:
            return None
        if auto and self.repeat == "one":
            return self.index
        if self.shuffle and n > 1:
            choices = [i for i in range(n) if i != self.index]
            return random.choice(choices)
        i = self.index + step
        if 0 <= i < n:
            return i
        if step > 0 and self.autoplay:
            j = self._append_folder_next()
            if j is not None:
                return j
        if self.repeat == "all" or not auto:
            return i % n
        return None

    def _append_folder_next(self):
        """Autoplay: queue the file after the current one in its folder (same kind: music after
        music, video after video, in the library's name order). Returns its queue index, or None
        at the end of the folder."""
        if not 0 <= self.index < len(self.queue):
            return None
        item = self.queue[self.index]
        path = item["path"] if isinstance(item, dict) else item
        if "://" in path:
            return None
        folder, name = os.path.split(path)
        kind = media_kind(name)
        if kind not in ("audio", "video"):
            return None
        try:
            names = sorted((f for f in os.listdir(folder) if not f.startswith(".") and media_kind(f) == kind
                            and os.path.isfile(os.path.join(folder, f))), key=str.lower)
        except OSError:
            return None
        later = [f for f in names if f.lower() > name.lower()]
        if not later:
            return None
        nxt = os.path.join(folder, later[0])
        new = {"path": nxt, "title": os.path.splitext(later[0])[0], "kind": kind}
        if isinstance(item, dict) and item.get("library") and item.get("rel") is not None:
            new.update(library=item["library"], rel=os.path.join(os.path.dirname(item["rel"]), later[0]))
        self.queue.append(new)
        log.info("autoplay: next in folder: %s", later[0])
        return len(self.queue) - 1

    def _uri(self, i):
        item = self.queue[i]
        path = item["path"] if isinstance(item, dict) else item
        return path if "://" in path else Gst.filename_to_uri(path)

    def _about_to_finish(self, playbin):
        nxt = self._next_index(auto=True)
        if nxt is not None:
            self._pending_next = nxt
            playbin.set_property("uri", self._uri(nxt))

    def _on_eos(self):
        self.state = "stopped"
        self.src.set_state(Gst.State.READY)
        self._black()
        self.emit_state()
        return False

    def _skip_after_error(self, gen):
        if gen != self.gen or not self.queue:
            return False
        if self.fail_streak >= len(self.queue):
            emit(ev="error", msg="No playable files in the queue")
            self.fail_streak = 0
            self.stop()
            return False
        nxt = self._next_index(1)     # never "repeat one" a file that fails
        if nxt is None or (nxt == self.index and len(self.queue) == 1):
            self.stop()
            return False
        self.play_index(nxt)
        return False

    def _update_title(self):
        if 0 <= self.index < len(self.queue):
            item = self.queue[self.index]
            self.title = item.get("title") if isinstance(item, dict) else os.path.basename(item)
            self.title = self.title or os.path.basename(item["path"] if isinstance(item, dict) else item)
        self.emit_state()

    def _black(self):
        """Push one black frame so a stopped player shows black instead of its last frame."""
        v = self.cfg.get("video")
        if not v:
            return
        p = Gst.parse_launch(f"videotestsrc pattern=black num-buffers=1 ! {internal_video_caps(v['format'])} ! "
                             f"intervideosink channel={self.vchan}")
        p.set_state(Gst.State.PLAYING)
        GLib.timeout_add(500, lambda: (p.set_state(Gst.State.NULL), False)[1])

    def play_index(self, i):
        if not (0 <= i < len(self.queue)):
            return
        self.index = i
        self._pending_next = None
        self.gen += 1
        self.src.set_state(Gst.State.READY)
        bus = self.src.get_bus()          # drop messages from the track we just left
        bus.set_flushing(True)
        bus.set_flushing(False)
        self.src.set_property("uri", self._uri(i))
        self.src.set_state(Gst.State.PLAYING)
        self.state = "playing"
        self._update_title()

    def stop(self):
        if self.src_type == "player":
            self.gen += 1
            self.src.set_state(Gst.State.READY)
            self.state = "stopped"
            self.position = 0
            self._black()
            self.emit_state()

    def command(self, c):
        cmd = c.get("cmd")
        if self.src_type != "player":
            return
        if cmd == "load":
            self.queue = list(c.get("items", []))
            if c.get("play", True) and self.queue:
                self.play_index(int(c.get("index", 0)))
            else:
                self.emit_state()
        elif cmd == "enqueue":
            was_empty = not self.queue
            self.queue.extend(c.get("items", []))
            if (was_empty or self.state == "stopped") and c.get("play_if_idle", True):
                self.play_index(len(self.queue) - len(c.get("items", [])) if not was_empty else 0)
            else:
                self.emit_state()
        elif cmd == "play":
            if self.state == "paused":
                self.src.set_state(Gst.State.PLAYING)
                self.state = "playing"
                self.emit_state()
            elif self.queue:
                self.play_index(self.index if 0 <= self.index < len(self.queue) else 0)
        elif cmd == "pause":
            if self.state == "playing":
                self.src.set_state(Gst.State.PAUSED)
                self.state = "paused"
                self.emit_state()
        elif cmd == "stop":
            self.stop()
        elif cmd in ("next", "prev"):
            i = self._next_index(1 if cmd == "next" else -1)
            if i is not None:
                self.play_index(i)
        elif cmd == "jump":
            self.play_index(int(c.get("index", 0)))
        elif cmd == "seek":
            if self.state in ("playing", "paused"):
                self.src.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                     int(float(c.get("position", 0)) * Gst.SECOND))
        elif cmd == "mode":
            if "repeat" in c:
                self.repeat = c["repeat"] if c["repeat"] in ("all", "one", "off") else "all"
            if "shuffle" in c:
                self.shuffle = bool(c["shuffle"])
            if "autoplay_folder" in c:
                self.autoplay = bool(c["autoplay_folder"])
            self.emit_state()
        elif cmd == "remove":
            i = int(c.get("index", -1))
            if 0 <= i < len(self.queue):
                playing_removed = i == self.index
                self.queue.pop(i)
                if i < self.index:
                    self.index -= 1
                if playing_removed:
                    if self.queue:
                        self.play_index(min(i, len(self.queue) - 1))
                    else:
                        self.stop()
                self.emit_state()
        elif cmd == "clear":
            self.queue = []
            self.index = 0
            self.stop()

    def emit_state(self):
        if self.src_type == "player" and self.state in ("playing", "paused"):
            ok, pos = self.src.query_position(Gst.Format.TIME)
            okd, dur = self.src.query_duration(Gst.Format.TIME)
            self.position = pos / Gst.SECOND if ok else 0.0
            self.duration = dur / Gst.SECOND if okd else 0.0
        emit(ev="state", state=self.state if self.src_type == "player" else "live", index=self.index,
             title=self.title, position=round(self.position, 2), duration=round(self.duration, 2),
             queue_len=len(self.queue), repeat=self.repeat, shuffle=self.shuffle, autoplay_folder=self.autoplay,
             queue=self.queue if self.src_type == "player" else [])
        return True

    # ------------------------------------------------------------------ run
    def start(self):
        self.build_output()
        self.build_source()
        self.out.set_state(Gst.State.PLAYING)
        if self.src_type == "player":
            self.src.set_state(Gst.State.READY)
            self._black()
            if self.queue and self.cfg["source"].get("autoplay", True):
                self.play_index(min(self.index, len(self.queue) - 1))
                at = float(self.cfg["source"].get("resume_at") or 0)
                if at > 2:
                    self._seek_when_ready(at)
        else:
            self.src.set_state(Gst.State.PLAYING)
        GLib.timeout_add(500, self.emit_state)
        emit(ev="ready")

    def _seek_when_ready(self, seconds, tries=100):
        """Seek once the new track has prerolled (polls every 100 ms for up to 10 s)."""
        gen = self.gen

        def attempt():
            nonlocal tries
            tries -= 1
            if self.gen != gen or tries <= 0:
                return False
            ok, dur = self.src.query_duration(Gst.Format.TIME)
            if not ok or dur <= 0:
                return True
            if seconds * Gst.SECOND >= dur - 5 * Gst.SECOND:
                return False
            if self.src.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                    int(seconds * Gst.SECOND)):
                log.info("resumed at %.0f s", seconds)
                return False
            return True
        GLib.timeout_add(100, attempt)

    def shutdown(self):
        for p in (self.src, self.out):
            if p:
                p.set_state(Gst.State.NULL)


# ======================================================================== receive role
class VideoReceiver:
    def __init__(self, cfg, loop):
        self.cfg = cfg
        self.loop = loop
        self.pipe = None
        self.shm = None
        self.seq = 0
        self.frames = 0
        self.last_t = time.time()
        self.fps = 0.0

    def start(self):
        from multiprocessing import shared_memory
        v = self.cfg["video"]
        fmt = v["format"]
        mw, mh = self.cfg.get("max_w", 1280), self.cfg.get("max_h", 720)
        scale = min(mw / fmt["width"], mh / fmt["height"], 1.0)
        dw, dh = max(2, int(fmt["width"] * scale) // 2 * 2), max(2, int(fmt["height"] * scale) // 2 * 2)
        self.shm = shared_memory.SharedMemory(name=self.cfg["shm_name"], create=False, track=False)
        if v["codec"] == "raw":
            caps = (f"application/x-rtp,media=video,clock-rate=90000,encoding-name=RAW,payload={v['payload']},"
                    f"sampling=YCbCr-4:2:2,depth=(string){fmt['depth']},width=(string){fmt['width']},"
                    f"height=(string){fmt['height']},colorimetry=(string)BT709")
            dec = "rtpvrawdepay"
        else:
            depay, decname = first_available(JXS_DEPAY), first_available(JXS_DEC)
            if not (depay and decname):
                raise RuntimeError("JPEG XS (ST 2110-22) is not available in this GStreamer")
            caps = f"application/x-rtp,media=video,clock-rate=90000,encoding-name=JXSV,payload={v['payload']}"
            dec = f"{depay} ! {decname}"
        src = (f"udpsrc name=src address={v['group']} port={v['port']} multicast-iface={self.cfg['ifname']} "
               f"buffer-size=67108864 caps=\"{caps}\"")
        desc = (f"{src} ! {dec} ! queue max-size-buffers=2 leaky=downstream ! videoconvert ! videoscale ! "
                f"video/x-raw,format=BGRx,width={dw},height={dh} ! appsink name=sink emit-signals=true "
                f"sync=false drop=true max-buffers=1")
        log.info("receive pipeline: %s", desc)
        self.pipe = Gst.parse_launch(desc)
        srcel = self.pipe.get_by_name("src")
        if v.get("source") and srcel.find_property("multicast-source"):
            srcel.set_property("multicast-source", v["source"])
        self.pipe.get_by_name("sink").connect("new-sample", self._on_sample)
        self.rx_packets, self.rx_lost, self._last_seq = 0, 0, None
        srcel.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._count_packet)
        bus = self.pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)
        self.pipe.set_state(Gst.State.PLAYING)
        GLib.timeout_add(1000, self._report)
        emit(ev="ready", width=dw, height=dh)

    def _count_packet(self, pad, info):
        """Count RTP packets and sequence-number gaps (dropped packets) as they arrive."""
        b = info.get_buffer()
        if b is not None and b.get_size() >= 4:
            seq = int.from_bytes(b.extract_dup(2, 2), "big")
            if self._last_seq is not None:
                gap = (seq - self._last_seq) & 0xFFFF
                if 1 < gap < 3000:
                    self.rx_lost += gap - 1
                if gap == 0 or gap >= 0x8000:     # duplicate or late/reordered: ignore
                    return Gst.PadProbeReturn.OK
            self._last_seq = seq
            self.rx_packets += 1
        return Gst.PadProbeReturn.OK

    def _on_sample(self, sink):
        sample = sink.emit("pull-sample")
        buf = sample.get_buffer()
        s = sample.get_caps().get_structure(0)
        w, h = s.get_value("width"), s.get_value("height")
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            n = min(len(info.data), self.shm.size - SHM_HEADER.size)
            self.shm.buf[SHM_HEADER.size:SHM_HEADER.size + n] = info.data[:n]
            buf.unmap(info)
            self.seq += 1
            SHM_HEADER.pack_into(self.shm.buf, 0, self.seq, w, h, w * 4, int(self.fps * 100))
            self.frames += 1
        return Gst.FlowReturn.OK

    def _report(self):
        now = time.time()
        self.fps = self.frames / max(1e-3, now - self.last_t)
        self.frames, self.last_t = 0, now
        emit(ev="stats", fps=round(self.fps, 2), seq=self.seq, packets=self.rx_packets, lost=self.rx_lost)
        return True

    def _on_message(self, bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            log.error("receive error: %s (%s)", err.message, dbg)
            emit(ev="error", msg=err.message, fatal=True)
            self.loop.quit()

    def command(self, c):
        pass

    def shutdown(self):
        if self.pipe:
            self.pipe.set_state(Gst.State.NULL)
        if self.shm:
            self.shm.close()


# ======================================================================== main
def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s worker %(levelname)s: %(message)s", datefmt="%H:%M:%S")
    Gst.init(None)
    line = b""
    while not line.endswith(b"\n"):          # config line, read unbuffered (see on_stdin)
        ch = os.read(sys.stdin.fileno(), 1)
        if not ch:
            return 1
        line += ch
    cfg = json.loads(line)
    loop = GLib.MainLoop()
    role = Sender(cfg, loop) if cfg["role"] == "send" else VideoReceiver(cfg, loop)

    fd = sys.stdin.fileno()
    os.set_blocking(fd, False)
    pending = bytearray()

    def on_stdin(ch, cond):
        # Read the raw fd: Python's buffered readline would hold later lines back until more
        # input arrived, so commands would run one step late.
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return True
        if not chunk:
            loop.quit()
            return False
        pending.extend(chunk)
        while b"\n" in pending:
            line, _, rest = bytes(pending).partition(b"\n")
            pending[:] = rest
            try:
                c = json.loads(line)
            except ValueError:
                continue
            if c.get("cmd") == "quit":
                loop.quit()
                return False
            try:
                role.command(c)
            except Exception as e:  # noqa: BLE001
                log.exception("command failed")
                emit(ev="error", msg=str(e))
        return True

    GLib.io_add_watch(GLib.IOChannel.unix_new(fd), GLib.PRIORITY_DEFAULT,
                      GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, on_stdin)
    try:
        role.start()
    except Exception as e:  # noqa: BLE001
        log.exception("start failed")
        emit(ev="error", msg=str(e), fatal=True)
        role.shutdown()
        return 2
    try:
        loop.run()
    finally:
        role.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
