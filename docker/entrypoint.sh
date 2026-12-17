#!/bin/sh
# Container start: optional overrides from the environment, then run the server.
set -e
mkdir -p "$XDG_RUNTIME_DIR" "$XDG_CONFIG_HOME/st2110-studio" /media
CFG="$XDG_CONFIG_HOME/st2110-studio/config.json"

# First start only: seed settings from environment variables (the web UI owns them afterwards).
if [ ! -f "$CFG" ]; then
    python3 - "$CFG" <<'PY'
import json, os, sys
cfg = {"node": {}, "ptp": {}}
env = os.environ.get
if env("NODE_NAME"):
    cfg["node"]["label"] = env("NODE_NAME")
if env("HTTP_PORT"):
    cfg["node"]["http_port"] = int(env("HTTP_PORT"))
if env("INTERFACE"):
    cfg["interface"] = env("INTERFACE")
cfg["ptp"]["mode"] = env("PTP_MODE", "leader")
cfg["ptp"]["domain"] = int(env("PTP_DOMAIN", "127"))
json.dump(cfg, open(sys.argv[1], "w"), indent=2)
PY
fi
echo "GStreamer: $(gst-inspect-1.0 --version | sed -n 2p)"
exec python3 -s -m st2110studio --server ${VERBOSE:+-v} "$@"
