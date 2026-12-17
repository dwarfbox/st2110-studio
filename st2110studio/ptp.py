"""PTP control: ptp4l configuration, role selection, status via the management socket,
and the grandmaster list written by the root discovery helper.

Privileged parts are installed once by system/install.sh:
  * st2110-ptp4l.service       runs ptp4l -f /etc/st2110/ptp4l.conf
  * st2110-ptp-discover.service listens for PTP Announce on all domains
  * a polkit rule letting this user start/stop those units and systemd-timesyncd
  * /etc/st2110 owned by this user so the app can write ptp4l.conf
"""
import json
import logging
import os
import socket
import struct
import threading
import time

from .util import run

log = logging.getLogger("ptp")

CONF_DIR = "/etc/st2110"
CONF_PATH = os.path.join(CONF_DIR, "ptp4l.conf")
UNIT = "st2110-ptp4l.service"
DISCOVER_FILE = "/run/st2110/ptp-masters.json"
UDS_RO = "/var/run/ptp4lro"

MODES = {
    "off": "Off (no PTP, NTP keeps the clock)",
    "follower": "Follower (sync to a grandmaster)",
    "auto": "Auto (best master clock algorithm)",
    "leader": "Leader (act as grandmaster)",
}
PROFILES = {
    "st2059-2": ("SMPTE ST 2059-2 (ST 2110)", dict(logAnnounceInterval=-2, announceReceiptTimeout=3,
                                                    logSyncInterval=-3, logMinDelayReqInterval=-3), 127),
    "aes67": ("AES67 media profile", dict(logAnnounceInterval=1, announceReceiptTimeout=3,
                                          logSyncInterval=-3, logMinDelayReqInterval=0), 0),
    "default": ("IEEE 1588 default (E2E)", dict(logAnnounceInterval=1, announceReceiptTimeout=3,
                                                logSyncInterval=0, logMinDelayReqInterval=0), 0),
}
PORT_STATES = {1: "INITIALIZING", 2: "FAULTY", 3: "DISABLED", 4: "LISTENING", 5: "PRE_MASTER",
               6: "MASTER", 7: "PASSIVE", 8: "UNCALIBRATED", 9: "SLAVE"}


def clock_id_str(b):
    """8 raw bytes -> '08-00-11-FF-FE-21-E1-B0' (format used in SDP ts-refclk)."""
    return "-".join(f"{x:02X}" for x in b)


def build_ptp4l_conf(*, iface, mode, domain, profile, priority1, priority2, hw_timestamping=False,
                     uds_ro=UDS_RO, uds=None, free_running_follower=False):
    intervals = PROFILES.get(profile, PROFILES["st2059-2"])[1]
    g = {
        "domainNumber": domain,
        **intervals,
        "network_transport": "UDPv4",
        "delay_mechanism": "E2E",
        "time_stamping": "hardware" if hw_timestamping else "software",
        "tx_timestamp_timeout": 10,
        "uds_ro_address": uds_ro,
        "uds_ro_file_mode": "0666",
        "summary_interval": 4,
        "dscp_event": 46,
        "dscp_general": 34,
    }
    if mode == "leader":
        g.update(priority1=min(priority1, 127), priority2=priority2, serverOnly=1,
                 clockClass=248, free_running=1)
    elif mode == "follower":
        g.update(priority1=255, priority2=255, clientOnly=1, clockClass=255)
        if free_running_follower:
            g["free_running"] = 1          # measure only (no right to set the clock)
    else:  # auto
        g.update(priority1=priority1, priority2=priority2, clockClass=248)
    if uds:
        g["uds_address"] = uds
    lines = ["# Written by ST2110 Studio - changes are overwritten on Apply", "[global]"]
    lines += [f"{k:<24}{v}" for k, v in g.items()]
    lines += ["", f"[{iface}]", ""]
    return "\n".join(lines)


class PtpManagement:
    """Minimal PTP management client over ptp4l's read-only UNIX socket (like `pmc -u`)."""

    IDS = {"DEFAULT_DATA_SET": 0x2000, "CURRENT_DATA_SET": 0x2001, "PARENT_DATA_SET": 0x2002,
           "PORT_DATA_SET": 0x2004, "TIME_STATUS_NP": 0xC000}

    def __init__(self, path=UDS_RO):
        self.path = path
        self.seq = 0

    def get(self, name, domain=0, timeout=0.3):
        mid = self.IDS[name]
        client = f"/tmp/st2110-pmc-{os.getpid()}-{threading.get_ident()}"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            if os.path.exists(client):
                os.unlink(client)
            s.bind(client)
            os.chmod(client, 0o666)
            s.settimeout(timeout)
            self.seq = (self.seq + 1) & 0xFFFF
            tlv = struct.pack("!HHH", 0x0001, 2, mid)
            body = b"\xff" * 10 + struct.pack("!BBBB", 0, 0, 0, 0)  # target all, hops, action GET
            hdr_len = 34
            length = hdr_len + len(body) + len(tlv)
            clock = os.getpid().to_bytes(8, "big")
            hdr = struct.pack("!BBHBBH8s4s8sHHBb", 0x0D, 0x02, length, domain, 0, 0,
                              b"\0" * 8, b"\0" * 4, clock, 0, self.seq, 0x04, 0x7F)
            s.sendto(hdr + body + tlv, self.path)
            data = s.recv(1500)
        except (OSError, socket.timeout):
            return None
        finally:
            s.close()
            try:
                os.unlink(client)
            except OSError:
                pass
        if len(data) < 54:
            return None
        tlv_type, tlv_len, rid = struct.unpack("!HHH", data[48:54])
        if tlv_type != 0x0001 or rid != mid:
            return None
        return self._parse(name, data[54:48 + 4 + tlv_len])

    @staticmethod
    def _parse(name, d):
        try:
            if name == "PARENT_DATA_SET":
                return {"parent": clock_id_str(d[0:8]) + f".{struct.unpack('!H', d[8:10])[0]}",
                        "gm_priority1": d[18], "gm_class": d[19], "gm_accuracy": d[20],
                        "gm_priority2": d[23], "gm_identity": clock_id_str(d[24:32])}
            if name == "TIME_STATUS_NP":
                master_offset, ingress = struct.unpack("!qq", d[0:16])
                gm_present = struct.unpack("!i", d[38:42])[0]
                return {"master_offset_ns": master_offset, "gm_present": bool(gm_present),
                        "gm_identity": clock_id_str(d[42:50])}
            if name == "PORT_DATA_SET":
                state = d[10]
                mpd = struct.unpack("!q", d[12:20])[0] / 65536
                return {"port_state": PORT_STATES.get(state, str(state)), "peer_mean_path_delay_ns": mpd}
            if name == "CURRENT_DATA_SET":
                steps, off, mpd = struct.unpack("!Hqq", d[0:18])
                return {"steps_removed": steps, "offset_ns": off / 65536, "mean_path_delay_ns": mpd / 65536}
            if name == "DEFAULT_DATA_SET":
                return {"priority1": d[4], "clock_class": d[5], "priority2": d[9],
                        "clock_identity": clock_id_str(d[10:18]), "domain": d[18]}
        except (IndexError, struct.error):
            return None
        return None


class DirectPtp:
    """Runs ptp4l as our own child process: for containers (no systemd/polkit), where the app
    runs as root with host networking. Leader needs nothing more; a follower needs CAP_SYS_TIME
    to steer the clock, without it ptp4l only measures (free_running)."""

    def __init__(self, runtime_dir):
        self.dir = runtime_dir
        self.conf = os.path.join(runtime_dir, "ptp4l.conf")
        self.uds_ro = os.path.join(runtime_dir, "ptp4lro")
        self.uds = os.path.join(runtime_dir, "ptp4l")
        self.proc = None
        self.log = []

    @staticmethod
    def binary():
        import shutil
        return shutil.which("ptp4l") or next((p for p in ("/usr/sbin/ptp4l", "/usr/bin/ptp4l")
                                              if os.path.exists(p)), None)

    @staticmethod
    def can_set_clock():
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("CapEff:"):
                        return bool(int(line.split()[1], 16) & (1 << 25))    # CAP_SYS_TIME
        except OSError:
            pass
        return False

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except Exception:  # noqa: BLE001
                self.proc.kill()
        self.proc = None

    def alive(self):
        return bool(self.proc and self.proc.poll() is None)

    def start(self, conf_text):
        import subprocess
        self.stop()
        os.makedirs(self.dir, exist_ok=True)
        with open(self.conf, "w") as f:
            f.write(conf_text)
        exe = self.binary()
        if not exe:
            raise RuntimeError("ptp4l (linuxptp) is not installed")
        self.proc = subprocess.Popen([exe, "-f", self.conf, "-m"], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True)

        def reader(p=self.proc):
            for line in p.stdout:
                self.log.append(line.rstrip())
                del self.log[:-200]
        threading.Thread(target=reader, daemon=True, name="ptp4l-log").start()


class PtpManager:
    def __init__(self, config, direct_dir=None):
        self.cfg = config
        self.direct = DirectPtp(direct_dir) if direct_dir else None
        self.mgmt = PtpManagement(self.direct.uds_ro if self.direct else UDS_RO)
        self.last_status = {}
        self.lock = threading.Lock()

    # -------------------------------------------------------------- setup state
    def setup_installed(self):
        if self.direct:
            return bool(self.direct.binary())
        return (os.path.exists(f"/etc/systemd/system/{UNIT}") and os.path.isdir(CONF_DIR)
                and os.access(CONF_DIR, os.W_OK))

    def service_active(self):
        if self.direct:
            return self.direct.alive()
        rc, out, _ = run(["systemctl", "is-active", UNIT])
        return out.strip() == "active"

    # -------------------------------------------------------------- apply
    def apply(self):
        """Write ptp4l.conf for the configured mode and (re)start services. Returns (ok, msg)."""
        p = self.cfg["ptp"]
        iface = self.cfg["interface"]
        if self.direct:
            return self._apply_direct(p, iface)
        if not self.setup_installed():
            return False, "PTP system setup is not installed (run system/install.sh with sudo)."
        mode = p["mode"]
        if mode == "off":
            run(["systemctl", "stop", UNIT])
            run(["systemctl", "start", "systemd-timesyncd.service"])
            return True, "PTP stopped; NTP (systemd-timesyncd) re-enabled."
        from .util import interface_info, missing_software_ts
        missing = missing_software_ts(iface)
        if missing:
            # ptp4l would exit at once ("does not support requested timestamping mode") and keep
            # restarting while NTP is off. Undo any earlier attempt and leave NTP in charge.
            run(["systemctl", "stop", UNIT])
            run(["systemctl", "start", "systemd-timesyncd.service"])
            return False, (f"PTP not started: {iface} can't do software timestamping "
                           f"(missing {', '.join(missing)}), which ptp4l needs. Wi-Fi drivers often "
                           f"lack it; use a wired interface. NTP keeps the clock.")
        conf = build_ptp4l_conf(iface=iface, mode=mode, domain=int(p["domain"]), profile=p["profile"],
                                priority1=int(p["priority1"]), priority2=int(p["priority2"]),
                                hw_timestamping=False and interface_info(iface)["phc"])
        try:
            with open(CONF_PATH, "w") as f:
                f.write(conf)
        except OSError as e:
            return False, f"Cannot write {CONF_PATH}: {e}"
        if mode == "leader":
            # Leader serves time from the system clock; let NTP keep it accurate.
            run(["systemctl", "start", "systemd-timesyncd.service"])
        else:
            # ptp4l steers the system clock; NTP would fight it.
            run(["systemctl", "stop", "systemd-timesyncd.service"])
        rc, _, err = run(["systemctl", "restart", UNIT], timeout=20)
        if rc != 0:
            return False, f"Failed to restart ptp4l: {err.strip()}"
        return True, f"ptp4l running as {mode} in domain {p['domain']} on {iface}."

    def _apply_direct(self, p, iface):
        mode = p["mode"]
        if mode == "off":
            self.direct.stop()
            return True, "PTP stopped."
        can_set = self.direct.can_set_clock()
        conf = build_ptp4l_conf(iface=iface, mode=mode, domain=int(p["domain"]), profile=p["profile"],
                                priority1=int(p["priority1"]), priority2=int(p["priority2"]),
                                uds_ro=self.direct.uds_ro, uds=self.direct.uds,
                                free_running_follower=not can_set)
        if mode != "leader" and not can_set:
            conf = conf.replace("[global]", "[global]\nfree_running            1", 1) if mode == "auto" else conf
        try:
            self.direct.start(conf)
        except (OSError, RuntimeError) as e:
            return False, f"Failed to start ptp4l: {e}"
        time.sleep(1.0)
        if not self.direct.alive():
            tail = " / ".join(self.direct.log[-3:])
            return False, f"ptp4l exited: {tail}"
        note = "" if mode == "leader" or can_set else \
            " (no CAP_SYS_TIME: measuring only, the clock is not steered - add --cap-add=SYS_TIME)"
        return True, f"ptp4l running as {mode} in domain {p['domain']} on {iface}{note}."

    def shutdown(self):
        if self.direct:
            self.direct.stop()

    # -------------------------------------------------------------- status
    def status(self):
        st = {"service": self.service_active(), "setup": self.setup_installed()}
        if st["service"]:
            dom = int(self.cfg["ptp"]["domain"])
            for name in ("PORT_DATA_SET", "CURRENT_DATA_SET", "PARENT_DATA_SET", "TIME_STATUS_NP", "DEFAULT_DATA_SET"):
                r = self.mgmt.get(name, dom)
                if r:
                    st.update(r)
        st["tai_offset_s"] = round((time.clock_gettime_ns(time.CLOCK_TAI) - time.time_ns()) / 1e9)
        state = st.get("port_state")
        st["locked"] = state == "SLAVE" and abs(st.get("master_offset_ns", 1e9)) < 100_000
        st["is_gm"] = state == "MASTER" and st.get("gm_identity") == st.get("clock_identity")
        with self.lock:
            self.last_status = st
        return st

    def refclk(self):
        """{'gmid', 'domain'} for SDP ts-refclk, or None if not synced to / serving PTP."""
        st = self.last_status
        if st.get("gm_identity") and (st.get("locked") or st.get("is_gm") or st.get("port_state") in ("SLAVE", "MASTER")):
            return {"gmid": st["gm_identity"], "domain": int(self.cfg["ptp"]["domain"])}
        return None

    def nmos_clock(self):
        """IS-04 clock object."""
        st = self.last_status
        if st.get("gm_identity"):
            return {"name": "clk0", "ref_type": "ptp", "traceable": False, "version": "IEEE1588-2008",
                    "gmid": st["gm_identity"].lower(), "locked": bool(st.get("locked") or st.get("is_gm"))}
        return {"name": "clk0", "ref_type": "internal"}

    @staticmethod
    def masters():
        """Grandmasters seen on the network by the discovery helper."""
        try:
            with open(DISCOVER_FILE) as f:
                data = json.load(f)
            return data.get("masters", []), data.get("updated", 0)
        except (OSError, ValueError):
            return None, 0
