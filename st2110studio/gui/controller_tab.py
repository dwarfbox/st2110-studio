"""NMOS Controller tab: browse every sender/receiver in the registry and connect them (IS-05)."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QSplitter, QVBoxLayout, QWidget)

from ..controller import Controller
from .common import make_table, run_async, selected_key, set_rows

FMT = {"urn:x-nmos:format:audio": "audio", "urn:x-nmos:format:video": "video",
       "urn:x-nmos:format:data": "data", "urn:x-nmos:format:mux": "mux"}


class ControllerTab(QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.snap = None
        self.busy = False
        v = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Query API:"))
        self.source = QComboBox()
        self.source.setMinimumWidth(320)
        self.manual = QLineEdit()
        self.manual.setPlaceholderText("http://host:port (manual)")
        self.manual.setVisible(False)
        self.source.currentIndexChanged.connect(lambda: self.manual.setVisible(self.source.currentData() == "manual"))
        self.auto = QCheckBox("Auto refresh")
        self.auto.setChecked(True)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        top.addWidget(self.source, 1)
        top.addWidget(self.manual, 1)
        top.addWidget(self.auto)
        top.addWidget(refresh)
        v.addLayout(top)

        split = QSplitter()
        gs = QGroupBox("Senders")
        ls = QVBoxLayout(gs)
        self.senders = make_table(["Node", "Label", "Format", "Media type", "Active"], stretch_col=1)
        ls.addWidget(self.senders)
        gr = QGroupBox("Receivers")
        lr = QVBoxLayout(gr)
        self.receivers = make_table(["Node", "Label", "Format", "Accepts", "Connected to"], stretch_col=1)
        lr.addWidget(self.receivers)
        split.addWidget(gs)
        split.addWidget(gr)
        v.addWidget(split, 1)

        bot = QHBoxLayout()
        self.connect_btn = QPushButton("Connect selected sender → receiver")
        self.connect_btn.clicked.connect(self.do_connect)
        self.disconnect_btn = QPushButton("Disconnect receiver")
        self.disconnect_btn.clicked.connect(self.do_disconnect)
        self.status = QLabel()
        self.status.setWordWrap(True)
        bot.addWidget(self.connect_btn)
        bot.addWidget(self.disconnect_btn)
        bot.addWidget(self.status, 1)
        v.addLayout(bot)
        self.timer = QTimer(self, interval=3000, timeout=self._tick)
        self.timer.start()
        self._fill_sources()
        self.refresh()

    def _fill_sources(self):
        cur = self.source.currentData()
        items = [("Automatic (best registry found via mDNS, else built-in)", "auto")]
        if self.studio.registry:
            items.append((f"Built-in registry (port {self.studio.server.port})", f"http://127.0.0.1:{self.studio.server.port}"))
        for r in self.studio.node.registries("query"):
            if not r["local"]:
                items.append((f"{r['url']}  (mDNS, priority {r['pri']})", r["url"]))
        items.append(("Manual URL…", "manual"))
        if [self.source.itemData(i) for i in range(self.source.count())] != [d for _, d in items]:
            self.source.blockSignals(True)
            self.source.clear()
            for t, d in items:
                self.source.addItem(t, d)
            i = self.source.findData(cur)
            self.source.setCurrentIndex(max(i, 0))
            self.source.blockSignals(False)

    def query_url(self):
        d = self.source.currentData()
        if d == "auto":
            return self.studio.query_url()
        if d == "manual":
            return self.manual.text().strip() or None
        return d

    def _tick(self):
        self._fill_sources()
        if self.auto.isChecked() and self.isVisible():
            self.refresh()

    def refresh(self):
        url = self.query_url()
        if not url:
            self.status.setText("No Query API available (enable the built-in registry or enter a URL).")
            return
        if self.busy:
            return
        self.busy = True

        def done(snap):
            self.busy = False
            self.snap = snap
            self._show(snap, url)

        def fail(msg):
            self.busy = False
            self.status.setText(f"Query failed: {msg}")
        run_async(lambda: Controller(url).snapshot(), on_done=done, on_error=fail)

    def _show(self, snap, url):
        lab = Controller.node_label
        rows, keys = [], []
        for s in sorted(snap["senders"].values(), key=lambda s: (lab(snap, s["device_id"]), s["label"])):
            flow = snap["flows"].get(s.get("flow_id")) or {}
            rows.append([lab(snap, s["device_id"]), s["label"], FMT.get(flow.get("format"), flow.get("format", "?")),
                         flow.get("media_type", "?"), "yes" if s.get("subscription", {}).get("active") else "no"])
            keys.append(s["id"])
        set_rows(self.senders, rows, keys)
        rows, keys = [], []
        for r in sorted(snap["receivers"].values(), key=lambda r: (lab(snap, r["device_id"]), r["label"])):
            sub = r.get("subscription", {})
            src = snap["senders"].get(sub.get("sender_id"))
            conn = (src["label"] if src else (sub.get("sender_id") or "(external)")) if sub.get("active") else "–"
            rows.append([lab(snap, r["device_id"]), r["label"], FMT.get(r.get("format"), r.get("format", "?")),
                         ", ".join(r.get("caps", {}).get("media_types", [])) or "any", conn])
            keys.append(r["id"])
        set_rows(self.receivers, rows, keys)
        self.status.setText(f"{len(snap['nodes'])} nodes · {len(snap['senders'])} senders · "
                            f"{len(snap['receivers'])} receivers from {url}")

    def do_connect(self):
        sid, rid = selected_key(self.senders), selected_key(self.receivers)
        if not (self.snap and sid and rid):
            self.status.setText("Select one sender and one receiver.")
            return
        url = self.query_url()
        self.status.setText("Connecting…")
        run_async(Controller(url).connect, self.snap, sid, rid,
                  on_done=lambda _: (self.status.setText("Connected."), self.refresh()),
                  on_error=lambda m: self.status.setText(f"Connect failed: {m}"))

    def do_disconnect(self):
        rid = selected_key(self.receivers)
        if not (self.snap and rid):
            self.status.setText("Select a receiver.")
            return
        run_async(Controller(self.query_url()).disconnect, self.snap, rid,
                  on_done=lambda _: (self.status.setText("Disconnected."), self.refresh()),
                  on_error=lambda m: self.status.setText(f"Disconnect failed: {m}"))
