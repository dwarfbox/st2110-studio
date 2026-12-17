"""Node tab: NMOS node identity, registry options, registration status, log."""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget)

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

        s = QGroupBox("Status")
        sf = QFormLayout(s)
        self.st = {}
        for k, t in [("id", "Node ID"), ("href", "Node API"), ("reg", "Registration"), ("registries", "Registries seen")]:
            lab = QLabel("–")
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lab.setWordWrap(True)
            sf.addRow(t, lab)
            self.st[k] = lab
        top.addWidget(s, 1)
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
