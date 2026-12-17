"""PTP tab: choose interface/role/domain/profile, see lock status and every grandmaster on the network."""
import os
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QPushButton, QSpinBox, QVBoxLayout, QWidget)

from ..ptp import MODES, PROFILES
from ..util import list_interfaces
from .common import make_table, run_async, selected_key, set_rows

INSTALL_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                              "system", "install.sh")


class PtpTab(QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.cfg = studio.cfg
        self.ptp = studio.engine.ptp
        v = QVBoxLayout(self)

        # setup banner
        self.banner = QGroupBox("One-time setup needed")
        bl = QHBoxLayout(self.banner)
        self.cmd = f"sudo bash {INSTALL_SCRIPT}"
        lab = QLabel("PTP control needs a one-time system setup (installs the ptp4l service, grandmaster discovery "
                     f"and a polkit rule). Run in a terminal:\n\n{self.cmd}")
        lab.setWordWrap(True)
        lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
        copy = QPushButton("Copy command")
        copy.clicked.connect(lambda: QApplication.clipboard().setText(self.cmd))
        bl.addWidget(lab, 1)
        bl.addWidget(copy)
        v.addWidget(self.banner)

        top = QHBoxLayout()
        # settings
        g = QGroupBox("Settings")
        f = QFormLayout(g)
        self.iface = QComboBox()
        self._iface_sig = None
        self._fill_interfaces()
        self.mode = QComboBox()
        for k, t in MODES.items():
            self.mode.addItem(t, k)
        self.profile = QComboBox()
        for k, (t, _, _) in PROFILES.items():
            self.profile.addItem(t, k)
        self.domain = QSpinBox(minimum=0, maximum=255)
        self.p1 = QSpinBox(minimum=0, maximum=255)
        self.p2 = QSpinBox(minimum=0, maximum=255)
        p = self.cfg["ptp"]
        self.mode.setCurrentIndex(self.mode.findData(p["mode"]))
        self.profile.setCurrentIndex(self.profile.findData(p["profile"]))
        self.domain.setValue(int(p["domain"]))
        self.p1.setValue(int(p["priority1"]))
        self.p2.setValue(int(p["priority2"]))
        self.profile.currentIndexChanged.connect(lambda: self.domain.setValue(PROFILES[self.profile.currentData()][2]))
        f.addRow("Network interface", self.iface)
        f.addRow("Role", self.mode)
        f.addRow("Profile", self.profile)
        f.addRow("Domain", self.domain)
        f.addRow("Priority 1", self.p1)
        f.addRow("Priority 2", self.p2)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.clicked.connect(self.apply)
        self.result = QLabel()
        self.result.setWordWrap(True)
        f.addRow(self.apply_btn, self.result)
        note = QLabel("Leader: this PC becomes grandmaster (priority 1 ≤ 127 so it wins), time from NTP.\n"
                      "Follower/Auto: ptp4l steers the system clock; NTP is stopped while PTP runs.\n"
                      "Lower priority wins the best-master election.")
        note.setStyleSheet("color: gray")
        f.addRow(note)
        top.addWidget(g, 1)

        # status
        s = QGroupBox("Status")
        sf = QFormLayout(s)
        self.status_labels = {}
        for key, title in [("service", "ptp4l"), ("port_state", "Port state"), ("gm", "Grandmaster"),
                           ("gm_quality", "GM priority / class"), ("offset", "Offset from master"),
                           ("delay", "Mean path delay"), ("steps", "Steps removed"),
                           ("clock", "This clock"), ("tai", "TAI − UTC"), ("sdp", "SDP ts-refclk")]:
            lab = QLabel("–")
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            sf.addRow(title, lab)
            self.status_labels[key] = lab
        top.addWidget(s, 1)
        v.addLayout(top)

        # grandmasters
        gm = QGroupBox("PTP grandmasters on the network (all domains)")
        gl = QVBoxLayout(gm)
        self.gm_table = make_table(["Domain", "Grandmaster", "Priority 1", "Class", "Accuracy", "Priority 2",
                                    "Steps", "Sender", "Seen"], stretch_col=1)
        gl.addWidget(self.gm_table)
        row = QHBoxLayout()
        self.gm_note = QLabel()
        self.gm_note.setStyleSheet("color: gray")
        follow = QPushButton("Follow selected grandmaster")
        follow.clicked.connect(self.follow_selected)
        row.addWidget(self.gm_note, 1)
        row.addWidget(follow)
        gl.addLayout(row)
        v.addWidget(gm, 1)

        self.timer = QTimer(self, interval=1000, timeout=self.refresh)
        self.timer.start()
        self.refresh()

    # ------------------------------------------------------------
    def _fill_interfaces(self):
        """(Re)fill the interface list, so adapters plugged in while the app runs show up.
        Keeps the user's current pick (or the configured interface) selected."""
        ifs = list_interfaces()
        sig = tuple((i["name"], i["ipv4"], i["phc"]) for i in ifs)
        if sig == self._iface_sig:
            return
        self._iface_sig = sig
        want = self.iface.currentData() or self.cfg["interface"]
        self.iface.blockSignals(True)
        self.iface.clear()
        for i in ifs:
            tag = f"{i['name']}  ({i['ipv4'] or 'no IPv4'}{', HW timestamping' if i['phc'] else ', software timestamping'})"
            self.iface.addItem(tag, i["name"])
        if self.iface.findData(want) < 0:
            # keep showing a configured interface that has gone away, rather than silently switching
            self.iface.addItem(f"{want}  (not present)", want)
        self.iface.setCurrentIndex(self.iface.findData(want))
        self.iface.blockSignals(False)

    def apply(self):
        old_iface = self.cfg["interface"]
        self.cfg["ptp"].update(mode=self.mode.currentData(), profile=self.profile.currentData(),
                               domain=self.domain.value(), priority1=self.p1.value(), priority2=self.p2.value())
        self.cfg.data["interface"] = self.iface.currentData()
        self.cfg.save()
        if old_iface != self.cfg["interface"]:
            eng = self.studio.engine
            for st in eng.list():
                eng.update(st.id)          # rebind streams to the new interface
            self.studio.node.mark_dirty()
        self.apply_btn.setEnabled(False)
        self.result.setText("Applying…")

        def done(res):
            ok, msg = res
            self.apply_btn.setEnabled(True)
            self.result.setText(("✔ " if ok else "✖ ") + msg)
        run_async(self.ptp.apply, on_done=done,
                  on_error=lambda m: (self.apply_btn.setEnabled(True), self.result.setText("✖ " + m)))

    def follow_selected(self):
        key = selected_key(self.gm_table)
        if not key:
            self.result.setText("Select a grandmaster in the list first.")
            return
        domain = int(key.split("|")[0])
        self.domain.setValue(domain)
        self.mode.setCurrentIndex(self.mode.findData("follower"))
        self.apply()

    def refresh(self):
        if self.isVisible():
            self._fill_interfaces()
        st = self.ptp.last_status or {}
        self.banner.setVisible(not st.get("setup", self.ptp.setup_installed()))
        L = self.status_labels
        L["service"].setText("running" if st.get("service") else "stopped")
        state = st.get("port_state", "–")
        locked = st.get("locked")
        if st.get("is_gm"):
            state += "  (this PC is grandmaster)"
        elif locked:
            state += "  ✔ locked"
        L["port_state"].setText(state if st.get("service") else "–")
        L["gm"].setText(st.get("gm_identity", "–") if st.get("service") else "–")
        if "gm_priority1" in st:
            L["gm_quality"].setText(f"{st['gm_priority1']} / {st['gm_priority2']} · class {st['gm_class']}")
        off = st.get("master_offset_ns")
        L["offset"].setText(f"{off:,.0f} ns" if off is not None and st.get("port_state") in ("SLAVE", "UNCALIBRATED") else "–")
        mpd = st.get("mean_path_delay_ns")
        L["delay"].setText(f"{mpd:,.0f} ns" if mpd else "–")
        L["steps"].setText(str(st.get("steps_removed", "–")))
        L["clock"].setText(st.get("clock_identity", "–"))
        L["tai"].setText(f"{st.get('tai_offset_s', '?')} s" + ("" if st.get("tai_offset_s") == 37 else "  (expected 37; set by ptp4l service start)"))
        ref = self.ptp.refclk()
        L["sdp"].setText(f"ptp=IEEE1588-2008:{ref['gmid']}:{ref['domain']}" if ref else "ptp=IEEE1588-2008:traceable")

        masters, updated = self.ptp.masters()
        if masters is None:
            self.gm_note.setText("Grandmaster discovery is not running (part of the one-time setup).")
            set_rows(self.gm_table, [], [])
            return
        stale = time.time() - updated > 5
        self.gm_note.setText("Discovery service not updating" if stale else f"{len(masters)} announcing")
        rows, keys = [], []
        for m in masters:
            rows.append([m["domain"], m["gm_identity"] + ("  (this PC)" if m.get("local") else ""), m["priority1"],
                         m["clock_class"], f"0x{m['accuracy']:02X}", m["priority2"], m["steps_removed"],
                         m["sender"], f"{time.time() - m['last_seen']:.0f}s ago"])
            keys.append(f"{m['domain']}|{m['sender_port']}")
        set_rows(self.gm_table, rows, keys)
