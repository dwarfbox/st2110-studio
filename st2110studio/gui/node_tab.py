"""Node tab: NMOS node identity, registry options, registration status, log."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget)

from ..security import LEVEL_TEXT, LISTEN_TEXT
from ..util import ring_log


class NodeTab(QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.cfg = studio.cfg
        n = self.cfg["node"]
        v = QVBoxLayout(self)
        top = QHBoxLayout()

        g = QGroupBox("NMOS node settings")
        f = QFormLayout(g)
        self.label = QLineEdit(n["label"])
        self.port = QSpinBox(minimum=1024, maximum=65535, value=int(n["http_port"]))
        self.reg_enabled = QCheckBox("Run built-in registry (Registration + Query API, advertised via mDNS)")
        self.reg_enabled.setChecked(n["registry_enabled"])
        self.reg_pri = QSpinBox(minimum=0, maximum=255, value=int(n["registry_priority"]))
        self.reg_to = QComboBox()
        for t, d in [("Automatic: best registry via mDNS, else built-in", "auto"),
                     ("Built-in registry", "builtin"), ("Specific URL", "url")]:
            self.reg_to.addItem(t, d)
        self.reg_to.setCurrentIndex(max(0, self.reg_to.findData(n["register_to"])))
        self.reg_url = QLineEdit(n["registry_url"])
        self.reg_url.setPlaceholderText("http://registry-host:port")
        f.addRow("Node label", self.label)
        f.addRow("HTTP port", self.port)
        f.addRow(self.reg_enabled)
        f.addRow("Registry priority", self.reg_pri)
        f.addRow("Register with", self.reg_to)
        f.addRow("Registry URL", self.reg_url)
        save = QPushButton("Save")
        save.clicked.connect(self.save)
        self.saved = QLabel()
        f.addRow(save, self.saved)
        top.addWidget(g, 1)

        a = QGroupBox("Access from other machines")
        av = QVBoxLayout(a)
        af = QFormLayout()
        pol = studio.policy
        self.sec_level = QComboBox()
        for k, t in LEVEL_TEXT.items():
            self.sec_level.addItem(t, k)
        self.sec_level.setCurrentIndex(max(0, self.sec_level.findData(pol.level)))
        self.sec_listen = QComboBox()
        for k, t in LISTEN_TEXT.items():
            self.sec_listen.addItem(t, k)
        self.sec_listen.setCurrentIndex(max(0, self.sec_listen.findData(pol.listen)))
        self.sec_origins = QLineEdit(", ".join(self.cfg.data.get("security", {}).get("trusted_origins") or []))
        self.sec_origins.setPlaceholderText("none (e.g. http://controller:8080)")
        af.addRow("Remote control", self.sec_level)
        af.addRow("Answer on", self.sec_listen)
        af.addRow("Trusted web origins", self.sec_origins)
        av.addLayout(af)
        note = QLabel("This computer can always change everything; web pages from other sites never can, unless "
                      "listed as trusted. Other nodes can always register with the built-in registry. With "
                      "\"connect streams only\", NMOS controllers can connect your senders and receivers but "
                      "not reroute your audio channels or change settings.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray")
        av.addWidget(note)
        row = QHBoxLayout()
        sec_save = QPushButton("Save")
        sec_save.clicked.connect(self.save_security)
        self.sec_saved = QLabel()
        row.addWidget(sec_save)
        row.addWidget(self.sec_saved, 1)
        av.addLayout(row)

        s = QGroupBox("Status")
        sf = QFormLayout(s)
        self.st = {}
        for k, t in [("id", "Node ID"), ("href", "Node API"), ("reg", "Registration"), ("registries", "Registries seen")]:
            lab = QLabel("–")
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lab.setWordWrap(True)
            sf.addRow(t, lab)
            self.st[k] = lab
        right = QVBoxLayout()
        right.addWidget(a)
        right.addWidget(s, 1)
        top.addLayout(right, 1)
        v.addLayout(top)

        lg = QGroupBox("Log")
        ll = QVBoxLayout(lg)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFont("monospace"))
        self.log.setMaximumBlockCount(2000)
        ll.addWidget(self.log)
        v.addWidget(lg, 1)
        self._log_counter = 0
        self.timer = QTimer(self, interval=1000, timeout=self.refresh)
        self.timer.start()
        self.refresh()

    def save(self):
        n = self.cfg["node"]
        restart = (int(n["http_port"]) != self.port.value() or n["registry_enabled"] != self.reg_enabled.isChecked()
                   or int(n["registry_priority"]) != self.reg_pri.value())
        n.update(label=self.label.text() or n["label"], http_port=self.port.value(),
                 registry_enabled=self.reg_enabled.isChecked(), registry_priority=self.reg_pri.value(),
                 register_to=self.reg_to.currentData(), registry_url=self.reg_url.text().strip())
        self.cfg.save()
        self.studio.node.mark_dirty()
        self.saved.setText("Saved. Restart the app to apply port/registry changes." if restart else "Saved.")

    def save_security(self):
        origins = [o.strip().rstrip("/") for o in self.sec_origins.text().replace(" ", ",").split(",") if o.strip()]
        bad = [o for o in origins if not o.startswith(("http://", "https://"))]
        if bad:
            self.sec_saved.setText(f"Not saved: origins must start with http:// or https:// ({bad[0]})")
            return
        with self.cfg.lock:
            sec = self.cfg.data.setdefault("security", {})
            sec.update(remote_control=self.sec_level.currentData(), listen=self.sec_listen.currentData(),
                       trusted_origins=origins)
            self.cfg.save()
        self.sec_saved.setText("Saved. Applies immediately.")

    def refresh(self):
        node = self.studio.node
        self.st["id"].setText(node.node_id)
        self.st["href"].setText(f"{node.base_href}/x-nmos/node/v1.3/")
        if node.registered:
            self.st["reg"].setText(f"✔ registered with {node.registry_url}")
        else:
            self.st["reg"].setText(f"✖ not registered ({node.reg_error or 'connecting'})")
        regs = node.registries("registration")
        self.st["registries"].setText("\n".join(f"{r['url']} (pri {r['pri']}{', this app' if r['local'] else ''})"
                                                for r in regs) or "none via mDNS")
        if ring_log.counter != self._log_counter:
            new = ring_log.counter - self._log_counter
            lines = list(ring_log.lines)[-min(new, len(ring_log.lines)):]
            self._log_counter = ring_log.counter
            self.log.appendPlainText("\n".join(lines))
