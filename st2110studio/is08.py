"""NMOS IS-08 Channel Mapping API v1.0, applied as PipeWire port links.

Inputs:  every audio receiver (its PipeWire source ports), the system default input, and every
         hardware capture device PipeWire knows (sound cards, USB interfaces, Bluetooth).
Outputs: every audio sender (its PipeWire sink ports), the system default output, and every
         hardware playback device.
"This computer's sound" ("computer-audio") is the default output's monitor: everything the
computer plays, following the default device when it changes. Routing it (or any monitor) back
into the same device is refused, since that is a feedback loop.
Every hardware playback device is also offered as an input through its monitor ports
("hw-mon-…"): whatever the device is playing, e.g. an interface's monitor/control-room mix.
Hardware devices get ids derived from their PipeWire node name ("hw-in-…" / "hw-out-…"), so the
same device keeps its id (and its routes) across restarts and re-plugging.
A reconcile loop keeps the links in place when streams restart.

Audio senders found through NMOS (the Query API) are offered as inputs too ("nmos-…"), until
something here receives them. Routing one of their channels creates a local receiver for that
sender, connects it with the sender's SDP, and routes from the receiver ("rx-…") instead.
Likewise audio receivers found through NMOS are offered as outputs ("nmos-out-…"): routing to
one creates a local sender, connects the remote receiver to it over IS-05, and routes to the
sender ("tx-…"). A remote receiver already fed by one of our senders shows as that sender.
"""
import copy
import hashlib
import logging
import threading

from .httpd import HttpError, Response, list_children
from .util import new_id, nmos_version, tai_from_version, tai_ns

log = logging.getLogger("is08")
BASE = "/x-nmos/channelmapping/v1.0"
LOCAL_IN, LOCAL_OUT = "local-in", "local-out"
COMPUTER_AUDIO = "computer-audio"      # what this computer is playing: the default output's monitor
HW_IN, HW_OUT, HW_MON = "hw-in-", "hw-out-", "hw-mon-"
NMOS_IN = "nmos-"
NMOS_OUT = "nmos-out-"
DISCOVER_EVERY = 5          # seconds between Query API polls
API_LABEL = {"alsa": "sound card", "bluez5": "Bluetooth", "jack": "JACK"}


def _hw_id(prefix, node_name):
    return prefix + hashlib.sha1(node_name.encode()).hexdigest()[:10]


def _chan_label(port):
    """'capture_FL' / 'playback_AUX3' -> 'FL' / 'AUX3'."""
    for pre in ("capture_", "playback_", "monitor_", "input_", "output_"):
        if port.startswith(pre):
            return port[len(pre):]
    return port


class ChannelMapper:
    def __init__(self, engine, config):
        self.engine = engine
        self.cfg = config
        self.lock = threading.RLock()
        self.managed = set()          # links we created: (src 'node:port', dst 'node:port')
        self.activations = {}         # activation id -> {activation, action, timer}
        self.last_activation = {"mode": None, "requested_time": None, "activation_time": None}
        self._stop = threading.Event()
        self.query_url = None         # callable -> Query API URL or None (set by Studio)
        self.own_node_id = None
        self.remote = {}              # nmos input id -> discovered sender info
        self.remote_out = {}          # nmos output id -> discovered receiver info
        self._discover_lock = threading.Lock()

    # ------------------------------------------------------------ io model
    @staticmethod
    def _short(sid):
        return sid.replace("-", "")[:12]

    def inputs(self):
        """{input_id: {name, parent, node, channels:[labels], ports:[port names]}}"""
        ports = self.engine.audio.ports()
        res = {}
        for s in self.engine.list("receiver", "audio"):
            node_ports = ports.get(s.node_name, {}).get("out", [])
            res[f"rx-{self._short(s.id)}"] = {
                "name": s.label, "description": f"ST 2110-30 receiver ({s.channels} ch)",
                "parent": {"type": "receiver", "id": s.id}, "node": s.node_name,
                "channels": s.channel_labels(), "ports": node_ports}
        dev = self.engine.audio.default_device("source")
        if dev:
            p = ports.get(dev, {}).get("out", [])
            res[LOCAL_IN] = {"name": "System default input", "description": self._dev_desc(dev),
                             "parent": {"type": None, "id": None},
                             "node": dev, "channels": [_chan_label(x) for x in p], "ports": p}
        sink = self.engine.audio.default_device("sink")
        if sink:
            # follows the default output: switch speakers/headphones and this keeps capturing
            mon = ports.get(sink, {}).get("monitor", [])
            res[COMPUTER_AUDIO] = {"name": "This computer's sound",
                                   "description": f"Everything playing on the default output ({self._dev_desc(sink)})",
                                   "parent": {"type": None, "id": None}, "node": sink, "monitor": True,
                                   "channels": [_chan_label(x) for x in mon], "ports": mon}
        res.update(self._hardware("in", ports))
        res.update(self._remote_inputs())
        return res

    # ------------------------------------------------------------ NMOS-discovered senders
    def _remote_inputs(self):
        received = {s.d.get("sender_id") for s in self.engine.list("receiver", "audio")}
        res = {}
        for iid, r in list(self.remote.items()):
            if r["sender_id"] in received:
                continue        # already here as a receiver ("rx-…")
            n = r["channels"]
            res[iid] = {"name": r["name"], "description": f"ST 2110-30 sender on {r['node']} (NMOS) · "
                                                          "route a channel to receive it",
                        "parent": {"type": None, "id": None}, "node": None,
                        "channels": r["labels"], "ports": [f"CH{i + 1}" for i in range(n)],
                        "remote": True, "sender_id": r["sender_id"]}
        return res

    def discover(self):
        """Refresh the list of audio senders other nodes advertise (blocking; run off the UI thread)."""
        url = self.query_url() if self.query_url else None
        if not url:
            self.remote = {}
            return
        from .controller import Controller
        c = Controller(url)
        with self._discover_lock:
            snap = c.snapshot()
            sources = {x["id"]: x for x in c._q("sources")}
        own = {s.id for s in self.engine.streams.values()}
        found = {}
        for snd in snap["senders"].values():
            if snd["id"] in own or not snd.get("manifest_href"):
                continue
            dev = snap["devices"].get(snd.get("device_id")) or {}
            if self.own_node_id and dev.get("node_id") == self.own_node_id:
                continue
            flow = snap["flows"].get(snd.get("flow_id")) or {}
            if flow.get("format") != "urn:x-nmos:format:audio" or \
                    flow.get("media_type", "").lower() not in ("audio/l24", "audio/l16"):
                continue
            if flow.get("sample_rate", {}).get("numerator", 48000) != 48000:
                continue
            chans = (sources.get(flow.get("source_id")) or {}).get("channels") or []
            labels = [c.get("label") or f"CH{i + 1}" for i, c in enumerate(chans)] or ["CH1", "CH2"]
            if not 1 <= len(labels) <= 8:
                continue
            node = Controller.node_label(snap, snd.get("device_id"))
            found[NMOS_IN + self._short(snd["id"])] = {
                "sender_id": snd["id"], "name": f"{node} · {snd['label']}", "node": node,
                "label": snd["label"], "manifest_href": snd["manifest_href"],
                "channels": len(labels), "labels": labels}
        self.remote = found

        outs = {}
        for rcv in snap["receivers"].values():
            if rcv["id"] in own or rcv.get("format") != "urn:x-nmos:format:audio":
                continue
            dev = snap["devices"].get(rcv.get("device_id")) or {}
            if self.own_node_id and dev.get("node_id") == self.own_node_id:
                continue
            types = [t.lower() for t in rcv.get("caps", {}).get("media_types", [])]
            if types and not {"audio/l24", "audio/l16"} & set(types):
                continue
            api = Controller.connection_api(snap, rcv.get("device_id"))
            if not api:
                continue
            sub = rcv.get("subscription") or {}
            fed_by = sub.get("sender_id") if sub.get("active") else None
            n = self._receiver_channels(rcv, snap, sources)
            node = Controller.node_label(snap, rcv.get("device_id"))
            outs[NMOS_OUT + self._short(rcv["id"])] = {
                "receiver_id": rcv["id"], "name": f"{node} · {rcv['label']}", "node": node,
                "label": rcv["label"], "api": api, "fed_by": fed_by, "channels": n}
        self.remote_out = outs

    @staticmethod
    def _receiver_channels(rcv, snap, sources):
        """Channels to offer for a remote receiver: its advertised channel_count cap, else what it
        currently receives, else 2."""
        best = 0
        for cs in rcv.get("caps", {}).get("constraint_sets", []):
            c = cs.get("urn:x-nmos:cap:format:channel_count") or {}
            best = max([best, int(c.get("maximum", 0) or 0)] + [int(x) for x in c.get("enum", []) if isinstance(x, int)])
        if not best:
            sub = rcv.get("subscription") or {}
            snd = snap["senders"].get(sub.get("sender_id") or "")
            flow = snap["flows"].get((snd or {}).get("flow_id") or "") or {}
            best = len((sources.get(flow.get("source_id")) or {}).get("channels") or [])
        return max(1, min(8, best or 2))

    def _remote_outputs(self):
        ours = {s.id for s in self.engine.list("sender", "audio")}
        res = {}
        for oid, r in list(self.remote_out.items()):
            if r["fed_by"] in ours:
                continue        # already fed by one of our senders ("tx-…")
            n = r["channels"]
            res[oid] = {"name": r["name"], "description": f"ST 2110-30 receiver on {r['node']} (NMOS) · "
                                                          "route a channel to send to it",
                        "source_id": None, "node": None,
                        "channels": [f"CH{i + 1}" for i in range(n)], "ports": [f"CH{i + 1}" for i in range(n)],
                        "remote": True, "receiver_id": r["receiver_id"]}
        return res

    def _materialize_out(self, oid):
        """Send to a discovered receiver: create a local sender and connect the receiver to it (IS-05).
        Returns the sender's output id."""
        r = self.remote_out.get(oid)
        if not r:
            raise HttpError(400, f"Unknown output {oid}")
        ours = {s.id: s for s in self.engine.list("sender", "audio")}
        if r["fed_by"] in ours:
            return f"tx-{self._short(r['fed_by'])}"
        from .nmos_node import http_json
        s = self.engine.add_sender("audio", f"to {r['name']}", channels=r["channels"])
        body = {"sender_id": s.id, "master_enable": True, "activation": {"mode": "activate_immediate"},
                "transport_file": {"data": self.engine.sender_sdp(s.id), "type": "application/sdp"}}
        try:
            code, resp = http_json("PATCH", f"{r['api']}/single/receivers/{r['receiver_id']}/staged", body)
        except Exception as e:  # noqa: BLE001
            code, resp = 0, str(e)
        if code not in (200, 202):
            self.engine.remove(s.id)
            raise HttpError(502, f"{r['name']} refused the connection ({code}): {resp}")
        r["fed_by"] = s.id
        new = f"tx-{self._short(s.id)}"
        with self.lock:
            pos = self.cfg.data.get("graph_positions", {})
            if oid in pos:
                pos[new] = pos[oid]
        log.info("sending to %s for channel mapping (sender %s)", r["name"], s.id)
        return new

    def _materialize(self, iid):
        """Receive a discovered sender locally; returns the new (or existing) receiver's input id."""
        r = self.remote.get(iid)
        if not r:
            raise HttpError(400, f"Unknown input {iid}")
        for s in self.engine.list("receiver", "audio"):
            if s.d.get("sender_id") == r["sender_id"]:
                return f"rx-{self._short(s.id)}"
        from .nmos_node import http_json
        code, sdp = http_json("GET", r["manifest_href"])
        if code != 200 or not isinstance(sdp, str):
            raise HttpError(502, f"Could not fetch the SDP of {r['name']} ({code})")
        s = self.engine.add_receiver("audio", r["name"], channels=r["channels"])
        try:
            self.engine.connect_receiver(s.id, sdp, sender_id=r["sender_id"])
        except ValueError as e:
            self.engine.remove(s.id)
            raise HttpError(400, f"Can't receive {r['name']}: {e}")
        new = f"rx-{self._short(s.id)}"
        with self.lock:            # keep the node where the user placed it in the graph
            pos = self.cfg.data.get("graph_positions", {})
            if iid in pos:
                pos[new] = pos[iid]
        log.info("receiving %s for channel mapping (receiver %s)", r["name"], s.id)
        return new

    def _dev_desc(self, node):
        d = self.engine.audio.devices().get(node)
        return d["description"] if d else node

    def _hardware(self, direction, ports):
        """Hardware devices as IS-08 inputs (direction 'in', capture) or outputs ('out', playback)."""
        res, monitors = {}, {}                          # monitors listed after the capture devices
        pdir = "out" if direction == "in" else "in"     # a capture device has output ports
        for node, d in sorted(self.engine.audio.devices().items(), key=lambda kv: kv[1]["description"]):
            kind = API_LABEL.get(d["api"], d["api"])
            nick = f" · {d['nick']}" if d["nick"] and d["nick"] != d["description"] else ""
            if direction == "in" and "out" in d["dirs"]:
                mon = ports.get(node, {}).get("monitor", [])
                if mon:
                    monitors[_hw_id(HW_MON, node)] = {
                        "name": f"{d['description']} (monitor)",
                        "description": f"{kind} monitor: what it plays{nick}",
                        "parent": {"type": None, "id": None}, "node": node, "monitor": True,
                        "channels": [_chan_label(x) for x in mon], "ports": mon, "hardware": True}
            if direction not in d["dirs"]:
                continue
            p = ports.get(node, {}).get(pdir, [])
            entry = {"name": d["description"],
                     "description": f"{kind} {'capture' if direction == 'in' else 'playback'}{nick}",
                     "node": node, "channels": [_chan_label(x) for x in p], "ports": p, "hardware": True}
            if direction == "in":
                entry["parent"] = {"type": None, "id": None}
                res[_hw_id(HW_IN, node)] = entry
            else:
                entry["source_id"] = None
                res[_hw_id(HW_OUT, node)] = entry
        res.update(monitors)
        return res

    def outputs(self):
        ports = self.engine.audio.ports()
        res = {}
        for s in self.engine.list("sender", "audio"):
            if s.group:          # fed by a media source, not PipeWire
                continue
            node_ports = ports.get(s.node_name, {}).get("in", [])
            res[f"tx-{self._short(s.id)}"] = {
                "name": s.label, "description": f"ST 2110-30 sender ({s.channels} ch)",
                "source_id": s.source_id, "node": s.node_name, "channels": s.channel_labels(), "ports": node_ports}
        dev = self.engine.audio.default_device("sink")
        if dev:
            p = ports.get(dev, {}).get("in", [])
            res[LOCAL_OUT] = {"name": "System default output", "description": self._dev_desc(dev),
                              "source_id": None, "node": dev, "channels": [_chan_label(x) for x in p], "ports": p}
        res.update(self._hardware("out", ports))
        res.update(self._remote_outputs())
        return res

    def active_map(self):
        outs = self.outputs()
        stored = self.cfg.data.setdefault("channel_map", {})
        res = {}
        for oid, o in outs.items():
            m = stored.get(oid, {})
            res[oid] = {str(i): m.get(str(i), {"input": None, "channel_index": None}) for i in range(len(o["channels"]))}
        return res

    # ------------------------------------------------------------ apply
    def apply_action(self, action):
        """action: {output_id: {"chan": {"input": id|None, "channel_index": n|None}}}"""
        outs, ins = self.outputs(), self.inputs()
        # a discovered receiver with nothing routed to it needs nothing done
        action = {oid: chans for oid, chans in action.items()
                  if not (oid.startswith(NMOS_OUT) and not any(r.get("input") for r in chans.values()))}
        remote = {ref.get("input") for chans in action.values() for ref in chans.values()
                  if str(ref.get("input") or "").startswith(NMOS_IN)}
        remote_out = {oid for oid in action if oid.startswith(NMOS_OUT)}
        if remote or remote_out:
            for oid, chans in action.items():      # validate before creating any stream
                if oid in remote_out:
                    r = self.remote_out.get(oid)
                    if not r:
                        raise HttpError(400, f"Unknown output {oid}")
                    for ch in chans:
                        if not ch.isdigit() or int(ch) >= r["channels"]:
                            raise HttpError(400, f"Output {oid} has no channel {ch}")
                elif oid not in outs:
                    raise HttpError(400, f"Unknown output {oid}")
                for ch, ref in chans.items():
                    inp, idx = ref.get("input"), ref.get("channel_index")
                    if inp in remote and (inp not in self.remote or not isinstance(idx, int)
                                          or not 0 <= idx < self.remote[inp]["channels"]):
                        raise HttpError(400, f"Input {inp} has no channel {idx}")
            swap = {iid: self._materialize(iid) for iid in remote}
            oswap = {oid: self._materialize_out(oid) for oid in remote_out}
            merged = {}
            for oid, chans in action.items():
                tgt = merged.setdefault(oswap.get(oid, oid), {})
                for ch, ref in chans.items():
                    tgt[ch] = dict(ref, input=swap.get(ref.get("input"), ref.get("input")))
            action = merged
            self.engine.audio._ports_cache = (0, None)
            outs, ins = self.outputs(), self.inputs()
        for oid, chans in action.items():
            if oid not in outs:
                raise HttpError(400, f"Unknown output {oid}")
            for ch, ref in chans.items():
                if not ch.isdigit() or int(ch) >= len(outs[oid]["channels"]):
                    raise HttpError(400, f"Output {oid} has no channel {ch}")
                inp = ref.get("input")
                if inp is not None:
                    if inp not in ins:
                        raise HttpError(400, f"Unknown input {inp}")
                    idx = ref.get("channel_index")
                    if not isinstance(idx, int) or not 0 <= idx < len(ins[inp]["channels"]):
                        raise HttpError(400, f"Input {inp} has no channel {idx}")
                    if ins[inp].get("monitor") and ins[inp]["node"] and ins[inp]["node"] == outs[oid].get("node"):
                        raise HttpError(400, f"{ins[inp]['name']} → {outs[oid]['name']} would play the device's "
                                             "sound back into itself (a feedback loop)")
        with self.lock:
            stored = self.cfg.data.setdefault("channel_map", {})
            for oid, chans in action.items():
                for ch, ref in chans.items():
                    stored.setdefault(oid, {})[ch] = {"input": ref.get("input"),
                                                       "channel_index": ref.get("channel_index") if ref.get("input") else None}
            self.cfg.save()
        self.reconcile()

    def desired_links(self):
        outs, ins = self.outputs(), self.inputs()
        want = set()
        for oid, chans in self.cfg.data.get("channel_map", {}).items():
            o = outs.get(oid)
            if not o:
                continue
            for ch, ref in chans.items():
                i = ins.get(ref.get("input"))
                idx = ref.get("channel_index")
                ch = int(ch)
                if not i or idx is None or ch >= len(o["ports"]) or idx >= len(i["ports"]):
                    continue
                want.add((f"{i['node']}:{i['ports'][idx]}", f"{o['node']}:{o['ports'][ch]}"))
        return want

    def reconcile(self):
        with self.lock:
            mapped = any(r.get("input") for chans in self.cfg.data.get("channel_map", {}).values()
                         for r in chans.values())
            if not mapped and not self.managed:
                return
            self.engine.audio._ports_cache = (0, None)
            want = self.desired_links()
            have = self.engine.audio.links()
            for src, dst in self.managed - want:
                if (src, dst) in have:
                    self.engine.audio.unlink(src, dst)
            for src, dst in want - have:
                self.engine.audio.link(src, dst)
            self.managed = want

    def start(self):
        def loop():
            while not self._stop.wait(3):
                try:
                    self.reconcile()
                except Exception:  # noqa: BLE001
                    log.exception("reconcile failed")

        def discover_loop():
            while True:
                try:
                    self.discover()
                except Exception as e:  # noqa: BLE001
                    log.debug("NMOS discovery failed: %s", e)
                if self._stop.wait(DISCOVER_EVERY):
                    return
        threading.Thread(target=discover_loop, name="is08-discover", daemon=True).start()
        threading.Thread(target=loop, name="is08-reconcile", daemon=True).start()

    def stop(self):
        self._stop.set()

    # ------------------------------------------------------------ routes
    def register_routes(self, r):
        r.add("GET", "/x-nmos/channelmapping", lambda **_: ["v1.0/"])
        r.add("GET", BASE, lambda **_: ["inputs/", "outputs/", "map/"])
        r.add("GET", BASE + "/inputs", lambda **_: list_children(self.inputs().keys()))
        r.add("GET", BASE + "/outputs", lambda **_: list_children(self.outputs().keys()))
        r.add("GET", BASE + "/inputs/{iid}", lambda iid=None, **_: (self._in(iid), ["parent/", "channels/", "caps/", "properties/"])[1])
        r.add("GET", BASE + "/inputs/{iid}/properties", lambda iid=None, **_: {k: self._in(iid)[k] for k in ("name", "description")})
        r.add("GET", BASE + "/inputs/{iid}/parent", lambda iid=None, **_: self._in(iid)["parent"])
        r.add("GET", BASE + "/inputs/{iid}/channels", lambda iid=None, **_: [{"label": c} for c in self._in(iid)["channels"]])
        r.add("GET", BASE + "/inputs/{iid}/caps", lambda iid=None, **_: (self._in(iid), {"reordering": True, "block_size": 1})[1])
        r.add("GET", BASE + "/outputs/{oid}", lambda oid=None, **_: (self._out(oid), ["properties/", "sourceid/", "channels/", "caps/"])[1])
        r.add("GET", BASE + "/outputs/{oid}/properties", lambda oid=None, **_: {k: self._out(oid)[k] for k in ("name", "description")})
        r.add("GET", BASE + "/outputs/{oid}/sourceid", lambda oid=None, **_: self._out(oid)["source_id"])
        r.add("GET", BASE + "/outputs/{oid}/channels", lambda oid=None, **_: [{"label": c} for c in self._out(oid)["channels"]])
        r.add("GET", BASE + "/outputs/{oid}/caps", lambda oid=None, **_: (self._out(oid), {"routable_inputs": None})[1])
        r.add("GET", BASE + "/map", lambda **_: ["active/", "activations/"])
        r.add("GET", BASE + "/map/active", lambda **_: {"activation": self.last_activation, "map": self.active_map()})
        r.add("GET", BASE + "/map/active/{oid}", lambda oid=None, **_: (self._out(oid), {"activation": self.last_activation, "map": {oid: self.active_map()[oid]}})[1])
        r.add("GET", BASE + "/map/activations", lambda **_: {k: {"activation": v["activation"], "action": v["action"]} for k, v in self.activations.items()})
        r.add("POST", BASE + "/map/activations", self._post_activation)
        r.add("GET", BASE + "/map/activations/{aid}", self._get_activation)
        r.add("DELETE", BASE + "/map/activations/{aid}", self._delete_activation)

    def _in(self, iid):
        i = self.inputs().get(iid)
        if not i:
            raise HttpError(404, f"input {iid} not found")
        return i

    def _out(self, oid):
        o = self.outputs().get(oid)
        if not o:
            raise HttpError(404, f"output {oid} not found")
        return o

    def _post_activation(self, body=None, **_):
        if not isinstance(body, dict) or "activation" not in body or "action" not in body:
            raise HttpError(400, "Body needs 'activation' and 'action'")
        act, action = body["activation"], body["action"]
        mode = act.get("mode")
        if mode == "activate_immediate":
            self.apply_action(action)
            now = nmos_version()
            self.last_activation = {"mode": mode, "requested_time": None, "activation_time": now}
            return Response({new_id(): {"activation": dict(self.last_activation), "action": action}}, 200)
        if mode not in ("activate_scheduled_relative", "activate_scheduled_absolute"):
            raise HttpError(400, f"Invalid activation mode {mode}")
        try:
            req = tai_from_version(act.get("requested_time"))
        except (AttributeError, ValueError) as e:
            raise HttpError(400, "requested_time must be '<seconds>:<nanoseconds>'") from e
        delay = req / 1e9 if mode == "activate_scheduled_relative" else (req - tai_ns()) / 1e9
        # validate now so a bad request fails immediately
        outs = self.outputs()
        for oid in action:
            if oid not in outs:
                raise HttpError(400, f"Unknown output {oid}")
        aid = new_id()
        at = tai_ns() + int(max(0, delay) * 1e9)
        activation = {"mode": mode, "requested_time": act.get("requested_time"),
                      "activation_time": f"{at // 1_000_000_000}:{at % 1_000_000_000}"}

        def fire():
            try:
                self.apply_action(action)
                self.last_activation = copy.deepcopy(activation)
            finally:
                self.activations.pop(aid, None)
        t = threading.Timer(max(0, delay), fire)
        t.daemon = True
        self.activations[aid] = {"activation": activation, "action": action, "timer": t}
        t.start()
        return Response({aid: {"activation": activation, "action": action}}, 202)

    def _get_activation(self, aid=None, **_):
        a = self.activations.get(aid)
        if not a:
            raise HttpError(404, "activation not found")
        return {"activation": a["activation"], "action": a["action"]}

    def _delete_activation(self, aid=None, **_):
        a = self.activations.pop(aid, None)
        if not a:
            raise HttpError(404, "activation not found")
        a["timer"].cancel()
        return Response(None, 204)
