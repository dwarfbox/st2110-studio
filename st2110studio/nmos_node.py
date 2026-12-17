"""NMOS IS-04: Node API, registration with a registry (discovered via mDNS), node adverts."""
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request

from .anc import RATES
from .httpd import HttpError, list_children
from .util import nmos_version

log = logging.getLogger("is04")

NODE_VER = "v1.3"
REG_VER = "v1.3"
FMT_AUDIO = "urn:x-nmos:format:audio"
FMT_DATA = "urn:x-nmos:format:data"
FMT_VIDEO = "urn:x-nmos:format:video"
MEDIA_SERVICE = "urn:x-st2110studio:media/v1"
TRANSPORT = "urn:x-nmos:transport:rtp.mcast"


def http_json(method, url, body=None, timeout=3):
    """-> (status, parsed body or text). Never raises for HTTP errors."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json, application/sdp, */*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode(errors="replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        status = e.code
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return 0, str(e)
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw


def _url_key(url):
    """Sort key for a registry URL: numeric IPv4 address, then port."""
    hostport = url.split("://", 1)[-1].split("/", 1)[0]
    host, _, port = hostport.rpartition(":")
    try:
        ip = tuple(int(x) for x in host.split("."))
    except ValueError:
        ip = (999,)
    return ip, int(port or 0)


class NmosNode:
    def __init__(self, engine, config, port):
        self.engine = engine
        self.cfg = config
        self.port = port
        self.node_version = nmos_version()
        self.device_version = self.node_version
        self.registry_url = None            # currently used registration API base
        self.registered = False
        self.reg_error = ""
        self.discovered = {}                # name -> {url, pri, host}
        self.zc = None
        self._adverts = []
        self._dirty = threading.Event()
        self._stop = threading.Event()
        self._registered_snapshot = {}      # (type,id) -> version
        self.cm_href_enabled = True
        engine.listeners.append(self._on_engine_event)

    # ------------------------------------------------------------ ids / hosts
    @property
    def node_id(self):
        return self.cfg["node"]["id"]

    @property
    def device_id(self):
        return self.cfg["node"]["device_id"]

    @property
    def host(self):
        return self.engine.iface["ipv4"] or "127.0.0.1"

    @property
    def base_href(self):
        return f"http://{self.host}:{self.port}"

    def _on_engine_event(self, event, sid):
        if event == "player":              # playback progress: nothing NMOS-visible changed
            return
        if event == "senders-changed":     # PTP reference changed: node clocks changed too
            self.node_version = nmos_version()
        self.device_version = nmos_version()
        self._dirty.set()

    def mark_dirty(self):
        self.node_version = nmos_version()
        self._dirty.set()

    # ------------------------------------------------------------ resources
    def node_resource(self):
        ifc = self.engine.iface
        mac = ifc["mac"].replace(":", "-").lower()
        clock = self.engine.ptp.nmos_clock()
        return {
            "id": self.node_id, "version": self.node_version, "label": self.cfg["node"]["label"],
            "description": "ST2110 Studio node", "tags": {},
            "href": self.base_href + "/", "hostname": socket.gethostname(),
            "api": {"versions": [NODE_VER], "endpoints": [{"host": self.host, "port": self.port,
                                                          "protocol": "http", "authorization": False}]},
            "caps": {}, "clocks": [clock],
            "services": [{"href": f"{self.base_href}/x-st2110/media/v1/", "type": MEDIA_SERVICE,
                          "authorization": False}],
            "interfaces": [{"name": ifc["name"], "chassis_id": mac, "port_id": mac}],
        }

    def device_resource(self):
        senders = [s.id for s in self.engine.list("sender")]
        receivers = [s.id for s in self.engine.list("receiver")]
        controls = [{"href": f"{self.base_href}/x-nmos/connection/v1.1/", "type": "urn:x-nmos:control:sr-ctrl/v1.1",
                     "authorization": False},
                    {"href": f"{self.base_href}/x-nmos/channelmapping/v1.0/", "type": "urn:x-nmos:control:cm-ctrl/v1.0",
                     "authorization": False}]
        if not self.engine.pipewire:
            controls = controls[:1]
        return {"id": self.device_id, "version": self.device_version, "label": self.cfg["node"]["label"],
                "description": "ST 2110-20/-22/-30/-40 device", "tags": {}, "type": "urn:x-nmos:device:generic",
                "node_id": self.node_id, "senders": senders, "receivers": receivers, "controls": controls}

    def source_resource(self, s):
        r = {"id": s.source_id, "version": s.version, "label": s.label, "description": s.label, "tags": {},
             "caps": {}, "device_id": self.device_id, "parents": [], "clock_name": "clk0"}
        if s.essence == "audio":
            r.update(format=FMT_AUDIO, channels=[{"label": c} for c in s.channel_labels()])
        elif s.essence == "video":
            rate = s.video_format().rate
            r.update(format=FMT_VIDEO, grain_rate={"numerator": rate.numerator, "denominator": rate.denominator})
        else:
            rate = RATES[s.anc_rate]
            r.update(format=FMT_DATA, grain_rate={"numerator": rate.numerator, "denominator": rate.denominator})
        return r

    def flow_resource(self, s):
        r = {"id": s.flow_id, "version": s.version, "label": s.label, "description": s.label, "tags": {},
             "source_id": s.source_id, "device_id": self.device_id, "parents": []}
        if s.essence == "audio":
            r.update(format=FMT_AUDIO, sample_rate={"numerator": 48000, "denominator": 1},
                     media_type=f"audio/{s.encoding}", bit_depth=24 if s.encoding == "L24" else 16)
        elif s.essence == "video":
            f = s.video_format()
            comps = [{"name": "Y", "width": f.width, "height": f.height, "bit_depth": f.depth},
                     {"name": "Cb", "width": f.width // 2, "height": f.height, "bit_depth": f.depth},
                     {"name": "Cr", "width": f.width // 2, "height": f.height, "bit_depth": f.depth}]
            r.update(format=FMT_VIDEO, frame_width=f.width, frame_height=f.height, interlace_mode="progressive",
                     colorspace="BT709", transfer_characteristic="SDR", components=comps,
                     grain_rate={"numerator": f.rate.numerator, "denominator": f.rate.denominator})
            if s.d.get("codec", "raw") == "raw":
                r["media_type"] = "video/raw"
            else:
                r.update(media_type="video/jxsv", profile="High444.12", level="2k-1", sublevel="Sublev3bpp",
                         bit_rate=int(s.mbps() * 1000))
        else:
            rate = RATES[s.anc_rate]
            dids = [{"DID": "0x60", "SDID": "0x60"}] + ([{"DID": "0x51", "SDID": "0x01"}] if s.d.get("anc_text") else [])
            r.update(format=FMT_DATA, media_type="video/smpte291", DID_SDID=dids,
                     grain_rate={"numerator": rate.numerator, "denominator": rate.denominator})
        return r

    def sender_resource(self, s):
        return {"id": s.id, "version": s.version, "label": s.label, "description": s.label, "tags": {},
                "flow_id": s.flow_id, "transport": TRANSPORT, "device_id": self.device_id,
                "manifest_href": f"{self.base_href}/x-nmos/connection/v1.1/single/senders/{s.id}/transportfile",
                "interface_bindings": [self.engine.iface["name"]],
                "subscription": {"receiver_id": s.d.get("receiver_id"),
                                 "active": bool(s.d.get("enabled") and s.d.get("rtp_enabled", True))}}

    def receiver_resource(self, s):
        r = {"id": s.id, "version": s.version, "label": s.label, "description": s.label, "tags": {},
             "device_id": self.device_id, "transport": TRANSPORT,
             "interface_bindings": [self.engine.iface["name"]],
             "subscription": {"sender_id": s.d.get("sender_id"),
                              "active": bool(s.d.get("enabled") and s.d.get("multicast_ip"))}}
        if s.essence == "audio":
            r.update(format=FMT_AUDIO, caps={"media_types": ["audio/L24", "audio/L16"]})
        elif s.essence == "video":
            from .media import formats as vf
            r.update(format=FMT_VIDEO, caps={"media_types": ["video/raw"] + (["video/jxsv"] if vf.available("jxs") else [])})
        else:
            r.update(format=FMT_DATA, caps={"media_types": ["video/smpte291"]})
        return r

    def all_resources(self):
        """Ordered list of (type, resource) as registration requires parents first."""
        senders = self.engine.list("sender")
        res = [("node", self.node_resource()), ("device", self.device_resource())]
        res += [("source", self.source_resource(s)) for s in senders]
        res += [("flow", self.flow_resource(s)) for s in senders]
        res += [("sender", self.sender_resource(s)) for s in senders]
        res += [("receiver", self.receiver_resource(s)) for s in self.engine.list("receiver")]
        return res

    # ------------------------------------------------------------ Node API routes
    def register_routes(self, router):
        r = router
        r.add("GET", "/", lambda **_: ["x-nmos/"])
        r.add("GET", "/x-nmos", lambda **_: self._x_nmos())
        r.add("GET", "/x-nmos/node", lambda **_: [f"{NODE_VER}/"])
        base = f"/x-nmos/node/{NODE_VER}"
        r.add("GET", base, lambda **_: list_children(["self", "sources", "flows", "devices", "senders", "receivers"]))
        r.add("GET", base + "/self", lambda **_: self.node_resource())
        for typ in ("sources", "flows", "devices", "senders", "receivers"):
            r.add("GET", f"{base}/{typ}", lambda typ=typ, **_: self._list(typ))
            r.add("GET", f"{base}/{typ}/{{rid}}", lambda typ=typ, rid=None, **_: self._item(typ, rid))

    def _x_nmos(self):
        apis = ["node/", "connection/"] + (["channelmapping/"] if self.engine.pipewire else [])
        if self.cfg["node"]["registry_enabled"]:
            apis += ["registration/", "query/"]
        return apis

    def _list(self, typ):
        single = typ[:-1]
        return [res for t, res in self.all_resources() if t == single]

    def _item(self, typ, rid):
        for res in self._list(typ):
            if res["id"] == rid:
                return res
        raise HttpError(404, f"{typ[:-1]} {rid} not found")

    # ------------------------------------------------------------ mDNS
    def start_mdns(self, registry_enabled):
        try:
            from zeroconf import ServiceBrowser, ServiceInfo, Zeroconf, IPVersion
        except ImportError:
            log.warning("python-zeroconf missing: no mDNS")
            return
        self.zc = Zeroconf(ip_version=IPVersion.V4Only)
        host = self.host
        name = f"st2110-studio-{self.node_id[:8]}"
        txt = {"api_proto": "http", "api_ver": "v1.3", "api_auth": "false"}

        def advertise(stype, props, inst):
            info = ServiceInfo(stype, f"{inst}.{stype}", addresses=[socket.inet_aton(host)], port=self.port,
                               properties=props, server=f"{name}.local.")
            try:
                self.zc.register_service(info, allow_name_change=True)
                self._adverts.append(info)
            except Exception as e:  # noqa: BLE001
                log.warning("mDNS advert %s failed: %s", stype, e)

        advertise("_nmos-node._tcp.local.", {**txt, "ver_slf": "0", "ver_src": "0", "ver_flw": "0",
                                             "ver_dvc": "0", "ver_snd": "0", "ver_rcv": "0"}, name)
        if registry_enabled:
            pri = str(self.cfg["node"]["registry_priority"])
            advertise("_nmos-register._tcp.local.", {**txt, "pri": pri}, name + "-reg")
            advertise("_nmos-query._tcp.local.", {**txt, "pri": pri}, name + "-qry")

        node = self

        class Listener:
            def add_service(self, zc, stype, sname):
                info = zc.get_service_info(stype, sname, timeout=2000)
                if not info or not info.addresses:
                    return
                props = {k.decode(): (v.decode() if v else "") for k, v in info.properties.items()}
                if "v1.3" not in props.get("api_ver", "v1.3"):
                    return
                ip = socket.inet_ntoa(info.addresses[0])
                proto = props.get("api_proto", "http")
                kind = "query" if "query" in stype else "registration"
                node.discovered[(kind, sname)] = {
                    "kind": kind, "name": sname, "pri": int(props.get("pri", 100) or 100),
                    "url": f"{proto}://{ip}:{info.port}", "local": ip == host and info.port == node.port}
                node._dirty.set()

            def remove_service(self, zc, stype, sname):
                for k in [k for k in node.discovered if k[1] == sname]:
                    node.discovered.pop(k, None)
                node._dirty.set()

            def update_service(self, zc, stype, sname):
                self.add_service(zc, stype, sname)

        self._browsers = [ServiceBrowser(self.zc, t, Listener()) for t in
                          ("_nmos-register._tcp.local.", "_nmos-query._tcp.local.")]

    def registries(self, kind="registration"):
        """Discovered registries of a kind, best first, deduplicated by URL.

        Lowest `pri` wins. Ties are broken by address, never by "is it mine", so every node on
        the network picks the same registry instead of each registering with its own.
        """
        seen = {}
        for v in self.discovered.values():
            if v["kind"] == kind and v["url"] not in seen:
                seen[v["url"]] = v
        return sorted(seen.values(), key=lambda v: (v["pri"], _url_key(v["url"])))

    # ------------------------------------------------------------ registration client
    def choose_registry(self):
        n = self.cfg["node"]
        mode = n["register_to"]
        if mode == "url" and n["registry_url"]:
            return n["registry_url"].rstrip("/")
        if mode == "builtin" and n["registry_enabled"]:
            return f"http://127.0.0.1:{self.port}"
        regs = self.registries()
        if regs and not regs[0]["local"]:
            return regs[0]["url"]
        if n["registry_enabled"]:
            return f"http://127.0.0.1:{self.port}"
        return None

    def start_registration(self):
        threading.Thread(target=self._reg_loop, name="is04-reg", daemon=True).start()

    def stop(self):
        self._stop.set()
        if self.registered and self.registry_url:
            http_json("DELETE", f"{self.registry_url}/x-nmos/registration/{REG_VER}/resource/nodes/{self.node_id}", timeout=1)
        if self.zc:
            for info in self._adverts:
                try:
                    self.zc.unregister_service(info)
                except Exception:  # noqa: BLE001
                    pass
            self.zc.close()

    def _reg_loop(self):
        last_hb = 0
        while not self._stop.is_set():
            url = self.choose_registry()
            if url != self.registry_url:
                if self.registered and self.registry_url:
                    http_json("DELETE", f"{self.registry_url}/x-nmos/registration/{REG_VER}/resource/nodes/{self.node_id}", timeout=1)
                self.registry_url = url
                self.registered = False
                self._registered_snapshot = {}
                if url:
                    log.info("using registry %s", url)
            if not url:
                self.reg_error = "no registry found"
                self._dirty.wait(2)
                self._dirty.clear()
                continue
            api = f"{url}/x-nmos/registration/{REG_VER}"
            try:
                if not self.registered or self._dirty.is_set():
                    self._dirty.clear()
                    self._sync_resources(api)
                    self.registered = True
                    self.reg_error = ""
                    last_hb = time.time()
                if time.time() - last_hb >= 5:
                    code, _ = http_json("POST", f"{api}/health/nodes/{self.node_id}")
                    if code == 404:
                        log.info("registry forgot us; re-registering")
                        self.registered = False
                        self._registered_snapshot = {}
                        continue
                    if code != 200:
                        raise RuntimeError(f"heartbeat failed ({code})")
                    last_hb = time.time()
            except RuntimeError as e:
                self.reg_error = str(e)
                self.registered = False
                self._registered_snapshot = {}
                log.warning("registration: %s", e)
                self._stop.wait(3)
                continue
            self._dirty.wait(1)

    def _sync_resources(self, api):
        current = {}
        for typ, res in self.all_resources():
            key = (typ, res["id"])
            current[key] = res["version"]
            if self._registered_snapshot.get(key) == res["version"]:
                continue
            code, body = http_json("POST", f"{api}/resource", {"type": typ, "data": res})
            if code not in (200, 201):
                raise RuntimeError(f"register {typ} failed ({code}): {body}")
        order = {"sender": 0, "receiver": 0, "flow": 1, "source": 2, "device": 3, "node": 4}
        for key in sorted(set(self._registered_snapshot) - set(current), key=lambda k: order[k[0]]):
            typ, rid = key
            http_json("DELETE", f"{api}/resource/{typ}s/{rid}")
        self._registered_snapshot = current
