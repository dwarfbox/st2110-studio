"""NMOS controller: reads a Query API and makes IS-05 connections between any senders/receivers."""
import logging

from .nmos_node import http_json

log = logging.getLogger("controller")


class Controller:
    def __init__(self, query_url):
        self.query_url = query_url.rstrip("/")

    def _q(self, typ):
        code, body = http_json("GET", f"{self.query_url}/x-nmos/query/v1.3/{typ}?paging.limit=1000")
        if code != 200 or not isinstance(body, list):
            raise RuntimeError(f"Query {typ} failed ({code}): {body}")
        return body

    def snapshot(self):
        """{nodes, devices, flows, senders, receivers} as id-keyed dicts."""
        out = {}
        for typ in ("nodes", "devices", "flows", "senders", "receivers"):
            out[typ] = {r["id"]: r for r in self._q(typ)}
        return out

    @staticmethod
    def node_label(snap, device_id):
        dev = snap["devices"].get(device_id)
        if not dev:
            return "?"
        node = snap["nodes"].get(dev.get("node_id"))
        return node["label"] if node else dev.get("label", "?")

    @staticmethod
    def connection_api(snap, device_id):
        dev = snap["devices"].get(device_id) or {}
        for c in dev.get("controls", []):
            if c.get("type", "").startswith("urn:x-nmos:control:sr-ctrl/v1.1"):
                return c["href"].rstrip("/")
        for c in dev.get("controls", []):
            if c.get("type", "").startswith("urn:x-nmos:control:sr-ctrl"):
                return c["href"].rstrip("/")
        return None

    def connect(self, snap, sender_id, receiver_id):
        snd = snap["senders"][sender_id]
        rcv = snap["receivers"][receiver_id]
        href = snd.get("manifest_href")
        if not href:
            raise RuntimeError("Sender has no manifest_href")
        code, sdp = http_json("GET", href)
        if code != 200 or not isinstance(sdp, str):
            raise RuntimeError(f"Could not fetch sender SDP ({code}): {sdp}")
        api = self.connection_api(snap, rcv["device_id"])
        if not api:
            raise RuntimeError("Receiver's device has no IS-05 Connection API")
        body = {"sender_id": sender_id, "master_enable": True, "activation": {"mode": "activate_immediate"},
                "transport_file": {"data": sdp, "type": "application/sdp"}}
        code, resp = http_json("PATCH", f"{api}/single/receivers/{receiver_id}/staged", body)
        if code not in (200, 202):
            raise RuntimeError(f"IS-05 connect failed ({code}): {resp}")
        return resp

    def disconnect(self, snap, receiver_id):
        rcv = snap["receivers"][receiver_id]
        api = self.connection_api(snap, rcv["device_id"])
        if not api:
            raise RuntimeError("Receiver's device has no IS-05 Connection API")
        body = {"sender_id": None, "master_enable": False, "activation": {"mode": "activate_immediate"}}
        code, resp = http_json("PATCH", f"{api}/single/receivers/{receiver_id}/staged", body)
        if code not in (200, 202):
            raise RuntimeError(f"IS-05 disconnect failed ({code}): {resp}")
        return resp
