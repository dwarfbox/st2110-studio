"""Who may use the HTTP APIs, and from where.

NMOS has no access control of its own here (IS-10 is not implemented), so this is what keeps a
desktop node from being driven by any web page or any machine that can reach it:

* Cross-site browser requests can't change anything. A request that changes something
  (POST/PUT/PATCH/DELETE) is refused when its Origin isn't this server itself or one of the
  trusted origins, or when its Host header names a host that isn't this machine (DNS rebinding).
  Reads keep the open CORS policy NMOS tools expect.
* Remote control level ("security.remote_control"), for requests from other machines:
    "none"         nothing can be changed from the network
    "connections"  other nodes and NMOS controllers may connect streams (IS-05) — the desktop default
    "all"          also channel mapping (IS-08), media sources/players and settings — the server default
  Registration with the built-in registry is always allowed: that is how other nodes appear.
  Requests from this machine (loopback) are always allowed.
* Listen scope ("security.listen"): "all" answers on every network; "media" only on the media
  interface's address (and loopback), e.g. not on Wi-Fi, a VPN or a docker bridge.
"""
import ipaddress
import logging
import socket
from urllib.parse import urlparse

log = logging.getLogger("security")

LEVELS = ("none", "connections", "all")
LISTEN = ("all", "media")
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
DEFAULTS = {"remote_control": None,   # None: "all" in server mode, else "connections"
            "listen": "all",
            "trusted_origins": []}    # e.g. ["http://controller.example:8080"] for a browser-based controller

LEVEL_TEXT = {
    "none": "Nothing can be changed from other machines",
    "connections": "Other machines may connect streams (IS-05) only",
    "all": "Other machines may change everything (connections, channel mapping, media, settings)",
}
LISTEN_TEXT = {"all": "Every network interface", "media": "Only the media network interface"}


class Denied(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _is_loopback(addr):
    try:
        return ipaddress.ip_address(addr.split("%")[0]).is_loopback
    except ValueError:
        return False


def _is_ip(host):
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _split_host(hostport):
    """'host:port' / '[v6]:port' / 'host' -> (host lowercased, port str or '')."""
    hp = (hostport or "").strip().lower()
    if hp.startswith("["):
        host, _, rest = hp[1:].partition("]")
        return host, rest.lstrip(":")
    if hp.count(":") == 1:
        host, port = hp.split(":")
        return host, port
    return hp, ""


class AccessPolicy:
    def __init__(self, cfg, iface=None, server_mode=False):
        self.cfg = cfg
        self.iface = iface              # callable -> {"name", "ipv4"} of the media interface
        self.server_mode = server_mode
        sec = cfg.data.setdefault("security", {})
        for k, v in DEFAULTS.items():
            sec.setdefault(k, v)
        names = {socket.gethostname().lower()}
        try:
            names.add(socket.getfqdn().lower())
        except OSError:
            pass
        self.hostnames = names | {n.split(".")[0] + ".local" for n in names} | {"localhost"}

    # ------------------------------------------------------------ settings
    @property
    def level(self):
        lv = self.cfg.data.get("security", {}).get("remote_control")
        if lv not in LEVELS:
            lv = "all" if self.server_mode else "connections"
        return lv

    @property
    def listen(self):
        lv = self.cfg.data.get("security", {}).get("listen")
        return lv if lv in LISTEN else "all"

    def trusted_origins(self):
        return {o.rstrip("/").lower() for o in self.cfg.data.get("security", {}).get("trusted_origins") or []}

    # ------------------------------------------------------------ checks
    def _media_ip(self):
        try:
            return (self.iface() or {}).get("ipv4") if self.iface else None
        except Exception:  # noqa: BLE001
            return None

    def check_listen(self, local_ip):
        """Raise Denied if this connection arrived on an interface we don't answer on."""
        if self.listen == "all" or _is_loopback(local_ip):
            return
        if local_ip != self._media_ip():
            raise Denied(403, "This node only answers on its media network interface")

    def _host_ok(self, host_header):
        host, _ = _split_host(host_header)
        if not host or _is_ip(host) or host in self.hostnames or host.endswith(".localhost"):
            return True
        return any(_split_host(urlparse(o).netloc)[0] == host for o in self.trusted_origins())

    def check(self, method, path, client_ip, host_header, origin):
        """Raise Denied if this request may not run. Reads always pass (subject to check_listen)."""
        if method not in WRITE_METHODS:
            return
        if not self._host_ok(host_header):
            raise Denied(403, f"Requests for host '{_split_host(host_header)[0]}' are not accepted here")
        if origin is not None:
            o = origin.strip().rstrip("/").lower()
            same = o in (f"http://{(host_header or '').lower()}", f"https://{(host_header or '').lower()}")
            if not same and o not in self.trusted_origins():
                raise Denied(403, "Changes from other web pages are not allowed "
                                  "(add the page's origin to security.trusted_origins to allow it)")
        if _is_loopback(client_ip):
            return
        if path.startswith("/x-nmos/registration"):
            return
        level = self.level
        if level == "all":
            return
        if level == "connections" and path.startswith("/x-nmos/connection"):
            return
        what = "stream connections" if path.startswith("/x-nmos/connection") else "this"
        raise Denied(403, f"Remote control of {what} is turned off on this node "
                          f"(setting: {LEVEL_TEXT[level].lower()})")

    def cors_origin_for_write(self, origin, host_header):
        """Origin to echo in a preflight for a write, or None to let the browser refuse it."""
        if not origin or not self._host_ok(host_header):
            return None
        o = origin.strip().rstrip("/").lower()
        if o in (f"http://{(host_header or '').lower()}", f"https://{(host_header or '').lower()}") \
                or o in self.trusted_origins():
            return origin
        return None
