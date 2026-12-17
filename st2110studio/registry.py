"""Built-in NMOS IS-04 registry: Registration API v1.3 + Query API v1.3 (REST + WebSocket subscriptions)."""
import copy
import json
import logging
import threading
import time

from .httpd import HttpError, Response, list_children
from .util import new_id, nmos_version

log = logging.getLogger("registry")
REG = "/x-nmos/registration/v1.3"
QRY = "/x-nmos/query/v1.3"
TYPES = ("node", "device", "source", "flow", "sender", "receiver")
PARENT = {"device": ("node_id", "node"), "source": ("device_id", "device"), "flow": ("device_id", "device"),
          "sender": ("device_id", "device"), "receiver": ("device_id", "device")}
HEALTH_TIMEOUT = 12.0


def _match(res, query):
    """Basic Query API filtering: ?key=value and ?a.b=value (string equality)."""
    for k, v in query.items():
        if k.startswith("paging.") or k.startswith("query."):
            continue
        cur = res
        for part in k.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return False
        if isinstance(cur, list):
            if v not in [str(x) for x in cur]:
                return False
        else:
            sval = str(cur).lower() if isinstance(cur, bool) else str(cur)
            if sval != v:
                return False
    return True


class Subscription:
    def __init__(self, sid, resource_path, params, max_update_rate_ms, persist, ws_href):
        self.id = sid
        self.resource_path = resource_path
        self.params = params
        self.max_update_rate_ms = max_update_rate_ms
        self.persist = persist
        self.ws_href = ws_href
        self.sockets = []
        self.created = time.time()

    def json(self):
        return {"id": self.id, "ws_href": self.ws_href, "max_update_rate_ms": self.max_update_rate_ms,
                "persist": self.persist, "secure": False, "authorization": False,
                "resource_path": self.resource_path, "params": self.params}


class Registry:
    def __init__(self, host_fn, port):
        self.host_fn = host_fn
        self.port = port
        self.store = {t: {} for t in TYPES}
        self.health = {}       # node_id -> last heartbeat
        self.subs = {}
        self.lock = threading.RLock()
        self._stop = threading.Event()

    # ------------------------------------------------------------ store
    def _put(self, typ, data):
        with self.lock:
            pre = self.store[typ].get(data["id"])
            self.store[typ][data["id"]] = data
            if typ == "node":
                self.health[data["id"]] = time.time()
        self._emit(typ, data["id"], pre, data)
        return pre is None

    def _delete(self, typ, rid):
        with self.lock:
            pre = self.store[typ].pop(rid, None)
            if pre is None:
                return False
            # cascade to children
            for ctyp, (field, ptyp) in PARENT.items():
                if ptyp == typ:
                    for cid in [c for c, d in self.store[ctyp].items() if d.get(field) == rid]:
                        self._delete(ctyp, cid)
            if typ == "node":
                self.health.pop(rid, None)
        self._emit(typ, rid, pre, None)
        return True

    def _gc_loop(self):
        while not self._stop.wait(1):
            now = time.time()
            with self.lock:
                expired = [n for n, t in self.health.items() if now - t > HEALTH_TIMEOUT]
            for n in expired:
                log.info("node %s missed heartbeats; removing", n)
                self._delete("node", n)

    def start(self):
        threading.Thread(target=self._gc_loop, name="registry-gc", daemon=True).start()

    def stop(self):
        self._stop.set()

    # ------------------------------------------------------------ registration API
    def _register(self, body=None, **_):
        if not isinstance(body, dict) or body.get("type") not in TYPES or not isinstance(body.get("data"), dict):
            raise HttpError(400, "Body must be {type, data}")
        typ, data = body["type"], body["data"]
        if "id" not in data or "version" not in data:
            raise HttpError(400, "Resource needs id and version")
        if typ in PARENT:
            field, ptyp = PARENT[typ]
            if data.get(field) not in self.store[ptyp]:
                raise HttpError(400, f"Parent {ptyp} {data.get(field)} is not registered")
        created = self._put(typ, data)
        loc = f"{REG}/resource/{typ}s/{data['id']}"
        return Response(data, 201 if created else 200, headers={"Location": loc})

    def _reg_get(self, typ=None, rid=None, **_):
        t = typ[:-1]
        if t not in TYPES or rid not in self.store[t]:
            raise HttpError(404, "Not found")
        return self.store[t][rid]

    def _reg_delete(self, typ=None, rid=None, **_):
        t = typ[:-1]
        if t not in TYPES or not self._delete(t, rid):
            raise HttpError(404, "Not found")
        return Response(None, 204)

    def _heartbeat(self, nid=None, **_):
        with self.lock:
            if nid not in self.store["node"]:
                raise HttpError(404, "Node not registered")
            self.health[nid] = time.time()
        return {"health": str(int(time.time()))}

    # ------------------------------------------------------------ query API
    def _query_list(self, typ=None, query=None, **_):
        t = typ[:-1]
        if t not in TYPES:
            raise HttpError(404, "Not found")
        with self.lock:
            items = [copy.deepcopy(r) for r in self.store[t].values() if _match(r, query or {})]
        return items

    def _query_item(self, typ=None, rid=None, **_):
        t = typ[:-1]
        if t not in TYPES or rid not in self.store[t]:
            raise HttpError(404, "Not found")
        return self.store[t][rid]

    def _sub_create(self, body=None, **_):
        if not isinstance(body, dict) or "resource_path" not in body:
            raise HttpError(400, "Subscription needs resource_path")
        path = body["resource_path"]
        if path.rstrip("/").lstrip("/").rstrip("s") not in TYPES and path not in ("", "/"):
            raise HttpError(400, f"Invalid resource_path {path}")
        params = body.get("params", {}) or {}
        rate = int(body.get("max_update_rate_ms", 100))
        persist = bool(body.get("persist", False))
        with self.lock:
            for s in self.subs.values():   # reuse identical subscription as the spec requires
                if s.resource_path == path and s.params == params and s.max_update_rate_ms == rate and s.persist == persist:
                    return Response(s.json(), 200)
            sid = new_id()
            ws = f"ws://{self.host_fn()}:{self.port}{QRY}/ws/?uid={sid}"
            sub = Subscription(sid, path, params, rate, persist, ws)
            self.subs[sid] = sub
        return Response(sub.json(), 201)

    def _sub_list(self, **_):
        return [s.json() for s in self.subs.values()]

    def _sub_get(self, sid=None, **_):
        if sid not in self.subs:
            raise HttpError(404, "Not found")
        return self.subs[sid].json()

    def _sub_delete(self, sid=None, **_):
        s = self.subs.get(sid)
        if not s:
            raise HttpError(404, "Not found")
        if not s.persist:
            raise HttpError(403, "Non-persistent subscriptions cannot be deleted")
        self.subs.pop(sid)
        return Response(None, 204)

    def _sub_type(self, sub):
        p = sub.resource_path.strip("/")
        return p[:-1] if p.endswith("s") else p

    def _grain(self, sub, data):
        now = nmos_version()
        return json.dumps({
            "grain_type": "event", "source_id": "registry", "flow_id": sub.id,
            "origin_timestamp": now, "sync_timestamp": now, "creation_timestamp": now,
            "rate": {"numerator": 0, "denominator": 1}, "duration": {"numerator": 0, "denominator": 1},
            "grain": {"type": "urn:x-nmos:format:data.event", "topic": f"/{self._sub_type(sub)}s/", "data": data}})

    def ws_handler(self, ws, query):
        sub = self.subs.get(query.get("uid"))
        if not sub:
            return
        t = self._sub_type(sub)
        with self.lock:
            sync = [{"path": rid, "pre": r, "post": r} for rid, r in self.store.get(t, {}).items() if _match(r, sub.params)]
            sub.sockets.append(ws)
        ws.send_text(self._grain(sub, sync))
        ws.serve_forever()
        with self.lock:
            if ws in sub.sockets:
                sub.sockets.remove(ws)
            if not sub.persist and not sub.sockets:
                self.subs.pop(sub.id, None)

    def _emit(self, typ, rid, pre, post):
        for sub in list(self.subs.values()):
            if self._sub_type(sub) != typ or not sub.sockets:
                continue
            m_pre = pre is not None and _match(pre, sub.params)
            m_post = post is not None and _match(post, sub.params)
            if not (m_pre or m_post):
                continue
            ev = {"path": rid}
            if m_pre:
                ev["pre"] = pre
            if m_post:
                ev["post"] = post
            msg = self._grain(sub, [ev])
            for ws in list(sub.sockets):
                ws.send_text(msg)

    # ------------------------------------------------------------ routes
    def register_routes(self, r):
        r.add("GET", "/x-nmos/registration", lambda **_: ["v1.3/"])
        r.add("GET", REG, lambda **_: ["resource/", "health/"])
        r.add("POST", REG + "/resource", self._register)
        r.add("GET", REG + "/resource/{typ}/{rid}", self._reg_get)
        r.add("DELETE", REG + "/resource/{typ}/{rid}", self._reg_delete)
        r.add("POST", REG + "/health/nodes/{nid}", self._heartbeat)
        r.add("GET", REG + "/health/nodes/{nid}", lambda nid=None, **_: self._heartbeat_get(nid))
        r.add("GET", "/x-nmos/query", lambda **_: ["v1.3/"])
        r.add("GET", QRY, lambda **_: list_children(["subscriptions"] + [t + "s" for t in TYPES]))
        r.add("POST", QRY + "/subscriptions", self._sub_create)
        r.add("GET", QRY + "/subscriptions", self._sub_list)
        r.add("GET", QRY + "/subscriptions/{sid}", self._sub_get)
        r.add("DELETE", QRY + "/subscriptions/{sid}", self._sub_delete)
        r.add("GET", QRY + "/{typ}", self._query_list)
        r.add("GET", QRY + "/{typ}/{rid}", self._query_item)
        r.ws(QRY + "/ws", self.ws_handler)

    def _heartbeat_get(self, nid):
        if nid not in self.health:
            raise HttpError(404, "Not found")
        return {"health": str(int(self.health[nid]))}
