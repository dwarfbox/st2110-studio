"""Channel Mapping tab (IS-08): route input channels to output channels."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QComboBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from .common import run_async


class MappingTab(QWidget):
    def __init__(self, studio):
        super().__init__()
        self.cm = studio.is08
        self.engine = studio.engine
        v = QVBoxLayout(self)
        top = QHBoxLayout()
        info = QLabel("IS-08 channel mapping. Each output channel takes one input channel. Inputs are ST 2110 receivers "
                      "and your local audio input; outputs are ST 2110 senders and your local audio output. "
                      "NMOS controllers can change this too.")
        info.setWordWrap(True)
        refresh = QPushButton("Reload")
        refresh.clicked.connect(self.rebuild)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.clicked.connect(self.apply)
        top.addWidget(info, 1)
        top.addWidget(refresh)
        top.addWidget(self.apply_btn)
        v.addLayout(top)
        self.status = QLabel()
        v.addWidget(self.status)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        v.addWidget(self.scroll, 1)
        self.combos = {}       # (output_id, ch) -> combo
        self._sig = None
        self.timer = QTimer(self, interval=2000, timeout=self._maybe_rebuild)
        self.timer.start()
        self.rebuild()

    def _signature(self, ins, outs):
        return (tuple((k, len(v["ports"])) for k, v in sorted(ins.items())),
                tuple((k, len(v["ports"])) for k, v in sorted(outs.items())))

    def _maybe_rebuild(self):
        if not self.isVisible():
            return

        def got(res):
            ins, outs = res
            if self._signature(ins, outs) != self._sig:
                self.rebuild(res)
        run_async(lambda: (self.cm.inputs(), self.cm.outputs()), on_done=got)

    def rebuild(self, io=None):
        ins, outs = io if io else (self.cm.inputs(), self.cm.outputs())
        self._sig = self._signature(ins, outs)
        active = self.cm.active_map()
        w = QWidget()
        lay = QVBoxLayout(w)
        self.combos = {}
        choices = [("— silent —", None, None)]
        for iid, i in ins.items():
            for idx, lab in enumerate(i["channels"]):
                if idx < len(i["ports"]):
                    choices.append((f"{i['name']} · {lab}", iid, idx))
        for oid, o in outs.items():
            g = QGroupBox(f"{o['name']}  ({o['description']})")
            grid = QGridLayout(g)
            if not o["ports"]:
                grid.addWidget(QLabel("Not available yet (stream not running)."), 0, 0)
            for ch, lab in enumerate(o["channels"]):
                if ch >= len(o["ports"]):
                    break
                grid.addWidget(QLabel(lab), ch, 0)
                cb = QComboBox()
                for text, iid, idx in choices:
                    cb.addItem(text, (iid, idx))
                cur = active.get(oid, {}).get(str(ch), {})
                for n in range(cb.count()):
                    if cb.itemData(n) == (cur.get("input"), cur.get("channel_index")):
                        cb.setCurrentIndex(n)
                grid.addWidget(cb, ch, 1)
                self.combos[(oid, ch)] = cb
            grid.setColumnStretch(1, 1)
            lay.addWidget(g)
        lay.addStretch(1)
        self.scroll.setWidget(w)
        self.status.setText(f"{len(ins)} inputs · {len(outs)} outputs")

    def apply(self):
        action = {}
        for (oid, ch), cb in self.combos.items():
            iid, idx = cb.currentData()
            action.setdefault(oid, {})[str(ch)] = {"input": iid, "channel_index": idx}
        try:
            self.cm.apply_action(action)
            self.status.setText("Mapping applied.")
        except Exception as e:  # noqa: BLE001
            self.status.setText(f"Failed: {getattr(e, 'message', e)}")
