"""NMOS IS-05 Connection API v1.1 (single + bulk) for senders and receivers."""
import copy
import logging
import threading

from .httpd import HttpError, Response, list_children
from .sdp import parse_sdp
from .util import nmos_version, tai_from_version, tai_ns

log = logging.getLogger("is05")
BASE = "/x-nmos/connection/v1.1"
TRANSPORT = "urn:x-nmos:transport:rtp.mcast"
NULL_ACT = {"mode": None, "requested_time": None, "activation_time": None}
MODES = ("activate_immediate", "activate_scheduled_relative", "activate_scheduled_absolute")


class ConnectionApi:
    def __init__(self, engine):
        self.engine = engine
        self.staged = {}          # id -> staged dict (without activation)
        self.pending = {}         # id -> (timer, activation dict)
        self.last_activation = {}  # id -> activation of last applied
        self.lock = threading.RLock()

    # ------------------------------------------------------------ views
    def _sender_active(self, s):
        ifc = self.engine.iface
        return {
            "sender_id": None if s.kind == "sender" else s.d.get("sender_id"),
            "receiver_id": s.d.get("receiver_id"),
            "master_enable": bool(s.d.get("enabled", True)),
            "transport_params": [{
                "source_ip": ifc["ipv4"], "destination_ip": s.dest_ip, "destination_port": s.dest_port,
                "source_port": s.dest_port, "rtp_enabled": bool(s.d.get("rtp_enabled", True))}],
        }

    def _receiver_active(self, s):
        sdp = s.d.get("sdp")
        return {
            "sender_id": s.d.get("sender_id"),
            "master_enable": bool(s.d.get("enabled") and s.d.get("multicast_ip")),
            "transport_file": {"data": sdp, "type": "application/sdp" if sdp else None},
            "transport_params": [{
                "source_ip": s.d.get("source_ip"), "multicast_ip": s.d.get("multicast_ip"),
                "interface_ip": self.engine.iface["ipv4"], "destination_port": s.d.get("port", 5004),
                "rtp_enabled": bool(s.d.get("rtp_enabled", True))}],
        }

    def active(self, s):
        a = self._sender_active(s) if s.kind == "sender" else self._receiver_active(s)
        if s.kind == "sender":
            a.pop("sender_id")
        else:
            a.pop("receiver_id", None)
        a["activation"] = self.last_activation.get(s.id, dict(NULL_ACT))
        return a

    def get_staged(self, s):
        with self.lock:
            st = self.staged.get(s.id)
            if st is None:
                st = self.active(s)
                st.pop("activation", None)
                if s.kind == "sender":
                    tp = st["transport_params"][0]
                    tp["source_ip"] = "auto"
                    tp["source_port"] = "auto"
                else:
                    st["transport_params"][0]["interface_ip"] = "auto"
                self.staged[s.id] = st
            out = copy.deepcopy(st)
            pend = self.pending.get(s.id)
            out["activation"] = dict(pend[1]) if pend else dict(NULL_ACT)
            return out

    def constraints(self, s):
        ip = self.engine.iface["ipv4"]
        if s.kind == "sender":
            return [{"source_ip": {"enum": [ip]}, "destination_ip": {}, "destination_port": {"minimum": 1024, "maximum": 65535},
                     "source_port": {}, "rtp_enabled": {}}]
        return [{"source_ip": {}, "multicast_ip": {}, "interface_ip": {"enum": [ip]},
                 "destination_port": {"minimum": 1024, "maximum": 65535}, "rtp_enabled": {}}]

    # ------------------------------------------------------------ patch / activate
    def patch(self, s, body):
        if not isinstance(body, dict):
            raise HttpError(400, "Body must be a JSON object")
        allowed = {"sender_id", "receiver_id", "master_enable", "activation", "transport_params", "transport_file"}
        bad = set(body) - allowed
        if bad or (s.kind == "sender" and "transport_file" in body) or (s.kind == "receiver" and "receiver_id" in body):
            raise HttpError(400, f"Unknown or invalid keys: {sorted(bad) or ['transport_file/receiver_id']}")
        with self.lock:
            if s.id in self.pending and "activation" not in body:
                raise HttpError(423, "Activation pending; staged parameters are locked")
            st = self.get_staged(s)
            st.pop("activation")
            for k in ("sender_id", "receiver_id", "master_enable"):
                if k in body:
                    st[k] = body[k]
            if "transport_file" in body:
                tf = body["transport_file"] or {}
                st["transport_file"] = {"data": tf.get("data"), "type": tf.get("type")}
                if tf.get("data"):
                    try:
                        info = parse_sdp(tf["data"])
                        self.engine.check_compatible(s, info)
                    except ValueError as e:
                        raise HttpError(400, f"Transport file rejected: {e}") from e
                    tp = st["transport_params"][0]
                    tp.update(multicast_ip=info["dest_ip"], source_ip=info["source_ip"], destination_port=info["port"])
            if "transport_params" in body:
                tps = body["transport_params"]
                if not isinstance(tps, list) or len(tps) != 1:
                    raise HttpError(400, "Exactly one transport_params leg is supported")
                cons = self.constraints(s)[0]
                for k, v in tps[0].items():
                    if k not in cons:
                        raise HttpError(400, f"Unknown transport parameter {k}")
                    if "enum" in cons[k] and v not in cons[k]["enum"] + ["auto"]:
                        raise HttpError(400, f"{k} must be one of {cons[k]['enum']}")
                st["transport_params"][0].update(tps[0])
            self.staged[s.id] = st

            act = body.get("activation")
            if not act or act.get("mode") is None:
                if act is not None and s.id in self.pending:
                    self.pending.pop(s.id)[0].cancel()   # cancel scheduled activation
                return Response(self.get_staged(s), 200)
            mode = act.get("mode")
            if mode not in MODES:
                raise HttpError(400, f"Invalid activation mode {mode}")
            if mode == "activate_immediate":
                out = copy.deepcopy(self.staged[s.id])
                out["activation"] = self._activate(s, {"mode": mode, "requested_time": None})
                return Response(out, 200)
            req = act.get("requested_time")
            try:
                req_ns = tai_from_version(req)
            except (AttributeError, ValueError) as e:
                raise HttpError(400, "requested_time must be '<seconds>:<nanoseconds>'") from e
            delay = req_ns / 1e9 if mode == "activate_scheduled_relative" else (req_ns - tai_ns()) / 1e9
            at = tai_ns() + int(max(0, delay) * 1e9)
            pend = {"mode": mode, "requested_time": req,
                    "activation_time": f"{at // 1_000_000_000}:{at % 1_000_000_000}"}
            if s.id in self.pending:
                self.pending.pop(s.id)[0].cancel()
            t = threading.Timer(max(0.0, delay), self._scheduled, args=(s.id, pend))
            t.daemon = True
            self.pending[s.id] = (t, pend)
            t.start()
            out = self.get_staged(s)
            return Response(out, 202)

    def _scheduled(self, sid, pend):
        with self.lock:
            self.pending.pop(sid, None)
            s = self.engine.get(sid)
            if s:
                self._activate(s, pend)

    def _activate(self, s, act):
        st = self.staged[s.id]
        tp = st["transport_params"][0]
        changes = {"enabled": bool(st.get("master_enable")), "rtp_enabled": bool(tp.get("rtp_enabled", True))}
        if s.kind == "sender":
            if tp.get("destination_ip") not in (None, "auto"):
                changes["dest_ip"] = tp["destination_ip"]
            if tp.get("destination_port") not in (None, "auto"):
                changes["dest_port"] = int(tp["destination_port"])
            changes["receiver_id"] = st.get("receiver_id")
            self.engine.update(s.id, **changes)
        else:
            sdp = (st.get("transport_file") or {}).get("data")
            info = parse_sdp(sdp) if sdp else {}

            def pick(param, sdp_key):
                v = tp.get(param)
                return info.get(sdp_key) if v in (None, "auto") else v

            changes.update(sdp=sdp, sender_id=st.get("sender_id"),
                           multicast_ip=pick("multicast_ip", "dest_ip"),
                           source_ip=pick("source_ip", "source_ip"),
                           port=int(pick("destination_port", "port") or 5004))
            if sdp and s.essence == "audio":
                changes.update(channels=info["channels"], encoding=(info["encoding"] or "L24").upper(),
                               channel_names=None)
            self.engine.update(s.id, **changes)
        now = nmos_version()
        done = {"mode": act["mode"], "requested_time": act.get("requested_time"), "activation_time": now}
        self.last_activation[s.id] = done
        # After activation the staged endpoint mirrors the new active state again
        self.staged.pop(s.id, None)
        log.info("IS-05 activated %s %s (%s)", s.kind, s.label, act["mode"])
        return done

    # ------------------------------------------------------------ routes
    def _stream(self, kind, sid):
        s = self.engine.get(sid)
        if not s or s.kind != kind:
            raise HttpError(404, f"{kind} {sid} not found")
        return s

    def register_routes(self, r):
        r.add("GET", "/x-nmos/connection", lambda **_: ["v1.1/"])
        r.add("GET", BASE, lambda **_: ["bulk/", "single/"])
        r.add("GET", BASE + "/single", lambda **_: ["senders/", "receivers/"])
        r.add("GET", BASE + "/bulk", lambda **_: ["senders/", "receivers/"])
        for kind in ("sender", "receiver"):
            p = f"{BASE}/single/{kind}s"
            r.add("GET", p, lambda kind=kind, **_: list_children([s.id for s in self.engine.list(kind)]))
            leaves = ["constraints", "staged", "active", "transporttype"] + (["transportfile"] if kind == "sender" else [])
            r.add("GET", p + "/{sid}", lambda kind=kind, sid=None, leaves=leaves, **_:
                  (self._stream(kind, sid), list_children(leaves))[1])
            r.add("GET", p + "/{sid}/constraints", lambda kind=kind, sid=None, **_: self.constraints(self._stream(kind, sid)))
            r.add("GET", p + "/{sid}/staged", lambda kind=kind, sid=None, **_: self.get_staged(self._stream(kind, sid)))
            r.add("PATCH", p + "/{sid}/staged", lambda kind=kind, sid=None, body=None, **_: self.patch(self._stream(kind, sid), body))
            r.add("GET", p + "/{sid}/active", lambda kind=kind, sid=None, **_: self.active(self._stream(kind, sid)))
            r.add("GET", p + "/{sid}/transporttype", lambda kind=kind, sid=None, **_: (self._stream(kind, sid), TRANSPORT)[1])
            r.add("POST", f"{BASE}/bulk/{kind}s", lambda kind=kind, body=None, **_: self._bulk(kind, body))
            r.add("GET", f"{BASE}/bulk/{kind}s", lambda **_: (_ for _ in ()).throw(HttpError(405, "Use POST")))
        r.add("GET", BASE + "/single/senders/{sid}/transportfile", self._transportfile)

    def _transportfile(self, sid=None, **_):
        s = self._stream("sender", sid)
        if not s.d.get("enabled", True) or not s.d.get("rtp_enabled", True):
            raise HttpError(404, "Sender is not active")
        return Response(self.engine.sender_sdp(sid), 200, "application/sdp")

    def _bulk(self, kind, body):
        if not isinstance(body, list):
            raise HttpError(400, "Bulk body must be an array")
        res = []
        for item in body:
            sid = item.get("id")
            try:
                resp = self.patch(self._stream(kind, sid), item.get("params") or {})
                res.append({"id": sid, "code": resp.code})
            except HttpError as e:
                res.append({"id": sid, "code": e.code, "error": e.message, "debug": None})
        return res
