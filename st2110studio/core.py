"""Studio: builds and owns every subsystem (engine, HTTP server, NMOS APIs, registry)."""
import fcntl
import logging
import os

from .security import AccessPolicy
from . import audio as _audio
from .config import Config
from .engine import Engine
from .httpd import Router, Server
from .is05 import ConnectionApi
from .is08 import ChannelMapper
from .nmos_node import NmosNode
from .registry import Registry

log = logging.getLogger("studio")


class AlreadyRunning(RuntimeError):
    pass


def acquire_instance_lock():
    """Hold an exclusive lock for this process's lifetime. Only one Studio may run per user:
    a second one would clean up the first one's PipeWire processes and fight over its port."""
    os.makedirs(_audio.RUNTIME_DIR, exist_ok=True)
    fd = os.open(os.path.join(_audio.RUNTIME_DIR, "instance.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise AlreadyRunning("ST2110 Studio is already running.") from None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


class Studio:
    """server=True: headless media server (Docker): no PipeWire, no IS-08, ptp4l run directly."""

    def __init__(self, config_path=None, server=False):
        from .media.api import MediaApi
        self._lock_fd = acquire_instance_lock()
        self.server_mode = server
        self.cfg = Config(config_path) if config_path else Config()
        if server:
            self.engine = Engine(self.cfg, pipewire=False,
                                 ptp_direct_dir=os.path.join(_audio.RUNTIME_DIR, "ptp"))
        else:
            self.engine = Engine(self.cfg)
        self.router = Router()
        self.policy = AccessPolicy(self.cfg, iface=lambda: self.engine.iface, server_mode=server)
        self.server = Server(int(self.cfg["node"]["http_port"]), self.router, self.policy)
        port = self.server.port
        self.node = NmosNode(self.engine, self.cfg, port)
        self.is05 = ConnectionApi(self.engine)
        self.is08 = None if server else ChannelMapper(self.engine, self.cfg)
        if self.is08:
            self.is08.query_url = self.query_url
            self.is08.own_node_id = self.node.node_id
        self.media = MediaApi(self)
        self.registry = Registry(lambda: self.node.host, port) if self.cfg["node"]["registry_enabled"] else None
        # Registry/query routes go first so /x-nmos/query/... isn't shadowed
        if self.registry:
            self.registry.register_routes(self.router)
        self.node.register_routes(self.router)
        self.is05.register_routes(self.router)
        if self.is08:
            self.is08.register_routes(self.router)
        self.media.register_routes(self.router)

    def start(self, mdns=True):
        self.engine.start()
        self.server.start()
        if self.registry:
            self.registry.start()
        if mdns:
            self.node.start_mdns(self.registry is not None)
        self.node.start_registration()
        if self.is08:
            self.is08.start()
        log.info("node %s ready at %s", self.cfg["node"]["label"], self.node.base_href)

    def query_url(self):
        """Query API to use for the controller: discovered (best priority) or built-in."""
        qs = self.node.registries("query")
        if qs and not qs[0]["local"]:
            return qs[0]["url"]
        if self.registry:
            return f"http://127.0.0.1:{self.server.port}"
        return None

    def shutdown(self):
        if self.is08:
            self.is08.stop()
        self.node.stop()
        if self.registry:
            self.registry.stop()
        self.server.stop()
        self.engine.shutdown()
