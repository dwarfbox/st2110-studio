"""Studio: builds and owns every subsystem (engine, HTTP server, NMOS APIs, registry)."""
import logging

from .config import Config
from .engine import Engine
from .httpd import Router, Server
from .is05 import ConnectionApi
from .is08 import ChannelMapper
from .nmos_node import NmosNode
from .registry import Registry

log = logging.getLogger("studio")


class Studio:
    def __init__(self, config_path=None):
        self.cfg = Config(config_path) if config_path else Config()
        self.engine = Engine(self.cfg)
        self.router = Router()
        self.server = Server(int(self.cfg["node"]["http_port"]), self.router)
        port = self.server.port
        self.node = NmosNode(self.engine, self.cfg, port)
        self.is05 = ConnectionApi(self.engine)
        self.is08 = ChannelMapper(self.engine, self.cfg)
        self.registry = Registry(lambda: self.node.host, port) if self.cfg["node"]["registry_enabled"] else None
        # Registry/query routes go first so /x-nmos/query/... isn't shadowed
        if self.registry:
            self.registry.register_routes(self.router)
        self.node.register_routes(self.router)
        self.is05.register_routes(self.router)
        self.is08.register_routes(self.router)

    def start(self, mdns=True):
        self.engine.start()
        self.server.start()
        if self.registry:
            self.registry.start()
        if mdns:
            self.node.start_mdns(self.registry is not None)
        self.node.start_registration()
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
        self.is08.stop()
        self.node.stop()
        if self.registry:
            self.registry.stop()
        self.server.stop()
        self.engine.shutdown()
