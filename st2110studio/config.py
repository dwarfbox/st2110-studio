"""Persistent settings (JSON in ~/.config/st2110-studio/config.json)."""
import copy
import json
import os
import threading

from .util import CONFIG_DIR, default_interface, new_id

CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULTS = {
    "interface": None,            # filled with default route interface
    "node": {
        "id": None,
        "device_id": None,
        "label": None,            # defaults to hostname
        "http_port": 8870,
        "registry_enabled": True,  # run built-in registry
        "registry_priority": 100,
        "register_to": "auto",     # "auto" (mDNS) | "builtin" | "url"
        "registry_url": "",
    },
    "ptp": {
        "mode": "off",            # off | follower | auto | leader
        "domain": 127,
        "profile": "st2059-2",    # st2059-2 | aes67 | default
        "priority1": 128,
        "priority2": 128,
    },
    "streams": [],                # list of stream dicts (see engine.Stream)
    "channel_map": {},            # IS-08 active map, output_id -> {chan: {input, channel_index}}
}


class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self.lock = threading.RLock()
        self.data = copy.deepcopy(DEFAULTS)
        if os.path.exists(path):
            try:
                with open(path) as f:
                    loaded = json.load(f)
                for k, v in loaded.items():
                    if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                        self.data[k].update(v)
                    else:
                        self.data[k] = v
            except (OSError, ValueError):
                pass
        changed = False
        if not self.data["interface"]:
            self.data["interface"] = default_interface()
            changed = True
        for key in ("id", "device_id"):
            if not self.data["node"][key]:
                self.data["node"][key] = new_id()
                changed = True
        if not self.data["node"]["label"]:
            self.data["node"]["label"] = os.uname().nodename
            changed = True
        if changed:
            self.save()

    def __getitem__(self, k):
        return self.data[k]

    def save(self):
        with self.lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)
