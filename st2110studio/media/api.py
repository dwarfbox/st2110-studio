"""HTTP API for media sources, players and libraries (/x-st2110/media/v1), plus the web UI (/ui).

Desktop ST2110 Studio clients find this API through the `services` entry of the node's IS-04
resource and use it to browse a server's libraries and drive its players. Files are only ever
named as (library, relative path): clients can't make the server open arbitrary paths."""
import ipaddress
import logging
import os

from ..httpd import HttpError, Response
from ..ptp import MODES, PROFILES
from ..security import LEVEL_TEXT as SEC_LEVELS, LISTEN_TEXT as SEC_LISTEN
from ..util import list_interfaces
from . import formats as vf
from .library import Library

log = logging.getLogger("media-api")
BASE = "/x-st2110/media/v1"
WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
PLAYER_CMDS = {"play", "pause", "stop", "next", "prev", "seek", "jump", "remove", "clear", "mode", "load", "enqueue"}


def _mcast(ip):
    try:
        return ipaddress.IPv4Address(ip).is_multicast
    except ValueError:
        return False


class MediaApi:
    def __init__(self, studio):
        self.studio = studio
        self.engine = studio.engine
        self.cfg = studio.cfg
        self.library = Library(self.cfg)

    # ------------------------------------------------------------ views
    def stream_view(self, s):
        if not s:
            return None
        base = self.studio.node.base_href
        v = {"id": s.id, "label": s.label, "essence": s.essence, "enabled": bool(s.d.get("enabled", True)),
             "dest_ip": s.dest_ip, "dest_port": s.dest_port, "mbps": round(s.mbps(), 1),
             "sdp_href": f"{base}/x-nmos/connection/v1.1/single/senders/{s.id}/transportfile"}
        if s.essence == "video":
            f = s.video_format()
            v.update(format=f.id, format_label=f.label, codec=s.d.get("codec", "raw"))
        else:
            v.update(channels=s.channels, encoding=s.d.get("encoding", "L24"))
        return v

    def source_view(self, g):
        vs, as_ = self.engine.group_streams(g)
        src = g.source
        out = {"id": g.id, "label": g.label, "enabled": bool(g.d.get("enabled", True)),
               "type": src.get("type"), "device": src.get("device"), "audio_from": src.get("audio_from"), "status": self.engine.group_status_text(g),
               "error": g.error, "video": self.stream_view(vs), "audio": self.stream_view(as_)}
        if src.get("type") == "player":
            out["player"] = self.engine.player_state(g)
        return out

    def _group(self, gid):
        g = self.engine.groups.get(gid)
        if not g:
            raise HttpError(404, f"media source {gid} not found")
        return g

    # ------------------------------------------------------------ routes
    def register_routes(self, r):
        r.add("GET", BASE, lambda **_: ["libraries/", "browse/", "search/", "sources/", "players/",
                                        "formats/", "capabilities/", "settings/"])
        r.add("GET", BASE + "/libraries", lambda **_: self.library.libraries())
        r.add("GET", BASE + "/browse", self._browse)
        r.add("GET", BASE + "/search", lambda query=None, **_: self.library.search((query or {}).get("q", "")))
        r.add("GET", BASE + "/sources", lambda **_: [self.source_view(g) for g in self.engine.groups.values()])
        r.add("POST", BASE + "/sources", self._create_source)
        r.add("GET", BASE + "/sources/{gid}", lambda gid=None, **_: self.source_view(self._group(gid)))
        r.add("PATCH", BASE + "/sources/{gid}", self._patch_source)
        r.add("DELETE", BASE + "/sources/{gid}", self._delete_source)
        r.add("GET", BASE + "/players", lambda **_: [self.source_view(g) for g in self.engine.groups.values()
                                                     if g.source.get("type") == "player"])
        r.add("GET", BASE + "/players/{gid}", lambda gid=None, **_: self.source_view(self._group(gid)))
        r.add("POST", BASE + "/players/{gid}/command", self._command)
        r.add("GET", BASE + "/formats", lambda **_: self.formats())
        r.add("GET", BASE + "/capabilities", lambda **_: self.capabilities())
        r.add("GET", BASE + "/settings", lambda **_: self.settings())
        r.add("PATCH", BASE + "/settings", self._patch_settings)
        r.add("GET", "/ui", self._ui)
        r.add("GET", "/ui/{name}", self._ui)

    def _ui(self, name=None, **_):
        name = name or "index.html"
        if "/" in name or name.startswith("."):
            raise HttpError(404, "Not found")
        path = os.path.join(WEB_DIR, name)
        if not os.path.isfile(path):
            raise HttpError(404, "Not found")
        ctype = {"html": "text/html; charset=utf-8", "js": "application/javascript", "css": "text/css",
                 "svg": "image/svg+xml"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
        with open(path, "rb") as f:
            return Response(f.read(), 200, ctype, {"Cache-Control": "no-cache"})

    def _browse(self, query=None, **_):
        q = query or {}
        try:
            return self.library.browse(q.get("library", ""), q.get("path", ""))
        except KeyError as e:
            raise HttpError(404, str(e)) from None
        except ValueError as e:
            raise HttpError(400, str(e)) from None
        except (FileNotFoundError, NotADirectoryError):
            raise HttpError(404, "folder not found") from None
        except PermissionError:
            raise HttpError(403, "no permission to read this folder") from None

    def _expand(self, refs):
        items = []
        for ref in refs or []:
            if not isinstance(ref, dict) or "library" not in ref:
                raise HttpError(400, "items must be {library, path}")
            try:
                items += self.library.items(ref["library"], ref.get("path", ""), recursive=ref.get("recursive", True))
            except KeyError as e:
                raise HttpError(404, str(e)) from None
            except ValueError as e:
                raise HttpError(400, str(e)) from None
            except FileNotFoundError:
                raise HttpError(404, f"not found: {ref.get('path')}") from None
        return items

    def _command(self, gid=None, body=None, **_):
        g = self._group(gid)
        body = body if isinstance(body, dict) else {}
        cmd = body.get("cmd")
        if cmd not in PLAYER_CMDS:
            raise HttpError(400, f"cmd must be one of {sorted(PLAYER_CMDS)}")
        c = {k: v for k, v in body.items() if k not in ("items",)}
        if cmd in ("load", "enqueue"):
            items = self._expand(body.get("items"))
            if not items:
                raise HttpError(400, "nothing playable there")
            c["items"] = items
        try:
            self.engine.player_command(g.id, c)
        except ValueError as e:
            raise HttpError(400, str(e)) from None
        return self.source_view(g)

    # ------------------------------------------------------------ sources CRUD
    def _check_video(self, v):
        if v is None:
            return None
        if not isinstance(v, dict):
            raise HttpError(400, "video must be an object or null")
        if v.get("format") and v["format"] not in vf.BY_ID:
            raise HttpError(400, f"unknown format {v['format']}")
        if v.get("codec", "raw") not in ("raw", "jxsv"):
            raise HttpError(400, "codec must be raw or jxsv")
        if v.get("codec") == "jxsv" and not vf.available("jxs"):
            raise HttpError(400, vf.why_unavailable("jxs"))
        if v.get("dest_ip") and not _mcast(v["dest_ip"]):
            raise HttpError(400, "video dest_ip must be a multicast address")
        return v

    def _check_audio(self, a):
        if a is None:
            return None
        if not isinstance(a, dict):
            raise HttpError(400, "audio must be an object or null")
        if not 1 <= int(a.get("channels", 2)) <= 8:
            raise HttpError(400, "channels must be 1-8")
        if a.get("dest_ip") and not _mcast(a["dest_ip"]):
            raise HttpError(400, "audio dest_ip must be a multicast address")
        return a

    def _create_source(self, body=None, **_):
        b = body if isinstance(body, dict) else {}
        src = b.get("source") or {"type": "player"}
        try:
            g = self.engine.add_media_source(b.get("label") or "Player", src, video=self._check_video(b.get("video")),
                                             audio=self._check_audio(b.get("audio")))
        except ValueError as e:
            raise HttpError(400, str(e)) from None
        return Response(self.source_view(g), 201)

    def _patch_source(self, gid=None, body=None, **_):
        g = self._group(gid)
        b = body if isinstance(body, dict) else {}
        vs, as_ = self.engine.group_streams(g)
        for key, s, check in (("video", vs, self._check_video), ("audio", as_, self._check_audio)):
            if key not in b or b[key] is None:
                continue
            ch = check(b[key])
            if not s:
                raise HttpError(400, f"this source has no {key} sender")
            changes = {}
            for k in ("dest_ip", "dest_port", "enabled", "format", "codec", "channels", "encoding", "bpp"):
                if k in ch:
                    changes[k] = int(ch[k]) if k in ("dest_port", "channels") else ch[k]
            if changes:
                self.engine.update(s.id, **changes)
        gch = {k: b[k] for k in ("label", "enabled", "source") if k in b}
        if gch:
            try:
                self.engine.update_group(g.id, **gch)
            except ValueError as e:
                raise HttpError(400, str(e)) from None
        return self.source_view(g)

    def _delete_source(self, gid=None, **_):
        self._group(gid)
        self.engine.remove_group(gid)
        return Response(None, 204)

    # ------------------------------------------------------------ info
    def formats(self):
        link = self.engine.link_mbps()
        used = self.engine.used_mbps()
        out = []
        for f in vf.FORMATS:
            out.append({"id": f.id, "label": f.label, "width": f.width, "height": f.height,
                        "rate": float(f.rate), "depth": f.depth, "raw_mbps": round(f.raw_mbps(), 1),
                        "jxs_mbps": round(f.jxs_mbps(vf.JXS_BPP), 1)})
        return {"formats": out, "default": vf.DEFAULT_FORMAT, "link_mbps": link, "used_mbps": round(used, 1),
                "interface": self.cfg["interface"]}

    def capabilities(self):
        c = vf.capabilities()
        return {k: {"available": ok, "reason": why} for k, (ok, why) in c.items()}

    def settings(self):
        ptp = self.engine.ptp
        st = dict(ptp.last_status)
        return {"node": {"label": self.cfg["node"]["label"], "id": self.cfg["node"]["id"],
                         "http_port": self.cfg["node"]["http_port"],
                         "registry_enabled": self.cfg["node"]["registry_enabled"],
                         "register_to": self.cfg["node"]["register_to"],
                         "registry_url": self.cfg["node"]["registry_url"]},
                "interface": self.cfg["interface"],
                "interfaces": [{"name": i["name"], "ipv4": i["ipv4"], "up": i["up"],
                                "speed": vf.link_mbps(i["name"])} for i in list_interfaces()],
                "ptp": dict(self.cfg["ptp"]), "ptp_modes": MODES,
                "ptp_profiles": {k: v[0] for k, v in PROFILES.items()},
                "ptp_status": {k: st.get(k) for k in ("service", "port_state", "gm_identity", "clock_identity",
                                                      "master_offset_ns", "locked", "is_gm", "setup")},
                "ptp_message": getattr(self, "_ptp_msg", ""),
                "libraries": self.library.libraries(),
                "security": {"remote_control": self.studio.policy.level, "listen": self.studio.policy.listen,
                             "trusted_origins": list(self.cfg.data.get("security", {}).get("trusted_origins") or []),
                             "levels": SEC_LEVELS, "listen_options": SEC_LISTEN}}

    def _patch_settings(self, body=None, **_):
        b = body if isinstance(body, dict) else {}
        restart = False
        if "node" in b:
            n = b["node"]
            for k in ("label", "register_to", "registry_url"):
                if k in n:
                    self.cfg["node"][k] = n[k]
                    restart = restart or k != "label"
            if "label" in n:
                self.studio.node.mark_dirty()
        if "interface" in b and b["interface"] != self.cfg["interface"]:
            if b["interface"] not in {i["name"] for i in list_interfaces()}:
                raise HttpError(400, "unknown interface")
            self.cfg.data["interface"] = b["interface"]
            restart = True
        if "security" in b:
            sec, cur = b["security"] or {}, self.cfg.data.setdefault("security", {})
            if "remote_control" in sec:
                if sec["remote_control"] not in SEC_LEVELS:
                    raise HttpError(400, "remote_control must be none, connections or all")
                cur["remote_control"] = sec["remote_control"]
            if "listen" in sec:
                if sec["listen"] not in SEC_LISTEN:
                    raise HttpError(400, "listen must be all or media")
                cur["listen"] = sec["listen"]
            if "trusted_origins" in sec:
                t = sec["trusted_origins"]
                if not isinstance(t, list) or not all(isinstance(x, str) and x.startswith(("http://", "https://"))
                                                      for x in t):
                    raise HttpError(400, "trusted_origins must be a list of http(s)://host[:port]")
                cur["trusted_origins"] = [x.rstrip("/") for x in t]
        if "libraries" in b:
            libs = b["libraries"]
            if not isinstance(libs, list) or not all(isinstance(x, dict) and x.get("path") for x in libs):
                raise HttpError(400, "libraries must be [{name, path}]")
            root = os.environ.get("ST2110_MEDIA_DIR")
            if root:
                # only folders under the media mount: a library can't expose /config or the system
                real_root = os.path.realpath(root)
                for x in libs:
                    rp = os.path.realpath(x["path"])
                    if rp != real_root and not rp.startswith(real_root.rstrip("/") + "/"):
                        raise HttpError(400, f"library folders must be inside {root} ({x['path']} is not)")
            self.cfg.data["libraries"] = [{"name": x.get("name") or "", "path": x["path"]} for x in libs]
        if "ptp" in b:
            p = b["ptp"]
            if "mode" in p and p["mode"] not in MODES:
                raise HttpError(400, "bad PTP mode")
            if "profile" in p and p["profile"] not in PROFILES:
                raise HttpError(400, "bad PTP profile")
            for k in ("mode", "profile"):
                if k in p:
                    self.cfg["ptp"][k] = p[k]
            for k in ("domain", "priority1", "priority2"):
                if k in p:
                    v = int(p[k])
                    if not 0 <= v <= 255:
                        raise HttpError(400, f"{k} must be 0-255")
                    self.cfg["ptp"][k] = v
        self.cfg.save()
        out = self.settings()
        if "ptp" in b:
            ok, msg = self.engine.ptp.apply()
            self._ptp_msg = msg
            out["ptp_message"] = msg
            out["ptp_ok"] = ok
        out["restart_needed"] = restart
        return out
