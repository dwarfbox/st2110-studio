#!/usr/bin/python3 -I
"""Lists every PTP grandmaster announcing on the network, on all domains.

Runs as root (needs a raw packet socket). Captures PTP Announce messages over
UDP/IPv4 (port 320) and Layer 2 (ethertype 0x88F7) and writes
/run/st2110/ptp-masters.json once a second, which ST2110 Studio reads.
Usage: st2110-ptp-discover [interface]   (default: all interfaces)
"""
import json
import os
import socket
import struct
import sys
import time

OUT_DIR = os.environ.get("ST2110_DISCOVER_DIR", "/run/st2110")
OUT = os.path.join(OUT_DIR, "ptp-masters.json")
EXPIRE = 15.0
ETH_P_ALL = 0x0003


def clock_id(b):
    return "-".join(f"{x:02X}" for x in b)


def parse_announce(ptp, src, ifname, outgoing):
    if len(ptp) < 64 or (ptp[0] & 0x0F) != 0x0B:   # messageType 0xB = Announce
        return None
    domain = ptp[4]
    utc_offset = struct.unpack("!h", ptp[44:46])[0]
    prio1 = ptp[47]
    clk_class, accuracy = ptp[48], ptp[49]
    variance = struct.unpack("!H", ptp[50:52])[0]
    prio2 = ptp[52]
    gm = clock_id(ptp[53:61])
    steps = struct.unpack("!H", ptp[61:63])[0]
    time_source = ptp[63]
    return {"domain": domain, "gm_identity": gm, "priority1": prio1, "priority2": prio2,
            "clock_class": clk_class, "accuracy": accuracy, "variance": variance,
            "steps_removed": steps, "time_source": time_source, "utc_offset": utc_offset,
            "sender": src, "sender_port": clock_id(ptp[20:28]) + f".{struct.unpack('!H', ptp[28:30])[0]}",
            "interface": ifname, "local": outgoing}


def main():
    ifname = sys.argv[1] if len(sys.argv) > 1 else None
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
    if ifname:
        s.bind((ifname, 0))
    s.settimeout(1.0)
    os.makedirs(OUT_DIR, exist_ok=True)
    os.chmod(OUT_DIR, 0o755)
    seen = {}
    last_write = 0
    while True:
        try:
            frame, addr = s.recvfrom(2048)
        except socket.timeout:
            frame = None
        if frame:
            ifn, proto, pkttype = addr[0], addr[1], addr[2]
            outgoing = pkttype == 4  # PACKET_OUTGOING
            info = None
            off = 14
            if proto == 0x8100 and len(frame) > 18:   # VLAN
                proto = struct.unpack("!H", frame[16:18])[0]
                off = 18
            if proto == 0x0800 and len(frame) > off + 28:
                ihl = (frame[off] & 0x0F) * 4
                if frame[off + 9] == 17:
                    src = socket.inet_ntoa(frame[off + 12:off + 16])
                    dport = struct.unpack("!H", frame[off + ihl + 2:off + ihl + 4])[0]
                    if dport == 320:
                        info = parse_announce(frame[off + ihl + 8:], src, ifn, outgoing)
            elif proto == 0x88F7:
                src = ":".join(f"{b:02x}" for b in frame[6:12])
                info = parse_announce(frame[off:], src, ifn, outgoing)
            if info:
                info["last_seen"] = time.time()
                seen[(info["domain"], info["sender_port"])] = info
        now = time.time()
        if now - last_write >= 1.0:
            for k in [k for k, v in seen.items() if now - v["last_seen"] > EXPIRE]:
                del seen[k]
            tmp = OUT + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"updated": now, "masters": sorted(seen.values(), key=lambda m: (m["domain"], m["priority1"]))}, f)
            os.chmod(tmp, 0o644)
            os.replace(tmp, OUT)
            last_write = now


if __name__ == "__main__":
    main()
