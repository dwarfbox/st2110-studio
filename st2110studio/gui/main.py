"""Main window."""
from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QLabel, QMainWindow, QTabWidget

from .controller_tab import ControllerTab
from .mapping import MappingTab
from .media import MediaTab
from .node_tab import NodeTab
from .ptp_tab import PtpTab
from .streams import StreamsTab


class MainWindow(QMainWindow):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.setWindowTitle(f"ST2110 Studio – {studio.cfg['node']['label']}")
        self.setWindowIcon(QIcon.fromTheme("audio-card", QIcon.fromTheme("network-wired")))
        self.resize(1180, 720)
        tabs = QTabWidget()
        tabs.addTab(StreamsTab(studio), "Streams")
        tabs.addTab(MediaTab(studio), "Media")
        tabs.addTab(PtpTab(studio), "PTP")
        tabs.addTab(MappingTab(studio), "Channel Mapping (IS-08)")
        tabs.addTab(ControllerTab(studio), "NMOS Controller")
        tabs.addTab(NodeTab(studio), "Node && Registry")
        self.setCentralWidget(tabs)
        self.ptp_label = QLabel()
        self.reg_label = QLabel()
        self.statusBar().addWidget(self.ptp_label, 1)
        self.statusBar().addPermanentWidget(self.reg_label)
        self.timer = QTimer(self, interval=1000, timeout=self.refresh)
        self.timer.start()
        self.refresh()

    def refresh(self):
        st = self.studio.engine.ptp.last_status or {}
        if not st.get("service"):
            ptp = "PTP: off (RTP clock = system time)"
        elif st.get("is_gm"):
            ptp = f"PTP: grandmaster · domain {self.studio.cfg['ptp']['domain']}"
        elif st.get("locked"):
            ptp = f"PTP: locked to {st.get('gm_identity')} · offset {st.get('master_offset_ns', 0):,} ns"
        else:
            ptp = f"PTP: {st.get('port_state', 'starting')}"
        self.ptp_label.setText(ptp)
        n = self.studio.node
        self.reg_label.setText(f"NMOS: {'registered · ' + n.registry_url if n.registered else 'not registered'}  ·  {n.base_href}")
