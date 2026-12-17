"""Streams tab: create, edit, connect and monitor ST 2110 senders and receivers."""
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QListWidget, QPlainTextEdit, QPushButton, QSpinBox,
                               QVBoxLayout, QWidget, QApplication)

from ..anc import RATES
from ..util import suggest_multicast
from .common import error, make_table, selected_key, set_rows

ESS_LABEL = {"audio": "Audio (2110-30)", "anc": "Ancillary (2110-40)", "video": "Video (2110-20/-22)"}
TX_ESSENCES = {k: v for k, v in ESS_LABEL.items() if k != "video"}   # video senders come from media sources


class SenderDialog(QDialog):
    def __init__(self, parent, engine, stream=None):
        super().__init__(parent)
        self.setWindowTitle("Edit sender" if stream else "Add sender")
        self.engine = engine
        f = QFormLayout(self)
        self.essence = QComboBox()
        for k, v in TX_ESSENCES.items():
            self.essence.addItem(v, k)
        self.label = QLineEdit(stream.label if stream else "")
        self.channels = QSpinBox(minimum=1, maximum=8, value=stream.d.get("channels", 2) if stream else 2)
        self.encoding = QComboBox()
        self.encoding.addItems(["L24", "L16"])
        self.dest_ip = QLineEdit(stream.dest_ip if stream else suggest_multicast(engine.used_multicast()))
        self.port = QSpinBox(minimum=1024, maximum=65535, value=stream.dest_port if stream else 5004)
        self.rate = QComboBox()
        self.rate.addItems(list(RATES))
        self.rate.setCurrentText(stream.d.get("anc_rate", "25") if stream else "25")
        self.text = QLineEdit(stream.d.get("anc_text", "") if stream else "")
        self.text.setPlaceholderText("optional text sent as DID 0x51/SDID 0x01")
        f.addRow("Essence", self.essence)
        f.addRow("Label", self.label)
        f.addRow("Channels", self.channels)
        f.addRow("Encoding", self.encoding)
        f.addRow("Multicast address", self.dest_ip)
        f.addRow("UDP port", self.port)
        f.addRow("Frame rate", self.rate)
        f.addRow("User text", self.text)
        if stream:
            self.essence.setCurrentIndex(list(TX_ESSENCES).index(stream.essence))
            self.essence.setEnabled(False)
            self.encoding.setCurrentText(stream.d.get("encoding", "L24"))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)
        self.essence.currentIndexChanged.connect(self._sync)
        self._sync()

    def _sync(self):
        audio = self.essence.currentData() == "audio"
        f = self.layout()
        for w in (self.channels, self.encoding):
            f.setRowVisible(w, audio)
        for w in (self.rate, self.text):
            f.setRowVisible(w, not audio)
        if not self.label.text():
            self.label.setPlaceholderText("Audio sender" if audio else "Ancillary sender")

    def values(self):
        return dict(essence=self.essence.currentData(),
                    label=self.label.text() or self.label.placeholderText(),
                    channels=self.channels.value(), encoding=self.encoding.currentText(),
                    dest_ip=self.dest_ip.text().strip(), dest_port=self.port.value(),
                    anc_rate=self.rate.currentText(), anc_text=self.text.text())


class ReceiverDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Add receiver")
        f = QFormLayout(self)
        self.essence = QComboBox()
        for k, v in ESS_LABEL.items():
            self.essence.addItem(v, k)
        self.label = QLineEdit()
        self.label.setPlaceholderText("Audio receiver")
        names = {"audio": "Audio receiver", "anc": "Ancillary receiver", "video": "Video receiver"}
        self.essence.currentIndexChanged.connect(
            lambda: self.label.setPlaceholderText(names[self.essence.currentData()]))
        f.addRow("Essence", self.essence)
        f.addRow("Label", self.label)
        f.addRow(QLabel("Connect it afterwards with \"Connect from SDP…\" or from the NMOS Controller tab."))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)


class SdpDialog(QDialog):
    def __init__(self, parent, title, text="", editable=False, engine=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(640, 420)
        v = QVBoxLayout(self)
        if editable and engine:
            row = QHBoxLayout()
            self.pick = QComboBox()
            self.pick.addItem("Paste an SDP below, load a file, or pick a local sender…", None)
            for s in engine.list("sender"):
                self.pick.addItem(f"Local sender: {s.label}", s.id)
            self.pick.currentIndexChanged.connect(lambda: self.pick.currentData() and
                                                  self.edit.setPlainText(engine.sender_sdp(self.pick.currentData())))
            load = QPushButton("Load file…")
            load.clicked.connect(self._load)
            row.addWidget(self.pick, 1)
            row.addWidget(load)
            v.addLayout(row)
        self.edit = QPlainTextEdit(text)
        self.edit.setFont(QFont("monospace"))
        self.edit.setReadOnly(not editable)
        v.addWidget(self.edit)
        bb = QDialogButtonBox((QDialogButtonBox.Ok | QDialogButtonBox.Cancel) if editable else QDialogButtonBox.Close)
        if not editable:
            copy = bb.addButton("Copy", QDialogButtonBox.ActionRole)
            copy.clicked.connect(lambda: QApplication.clipboard().setText(self.edit.toPlainText()))
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _load(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open SDP", "", "SDP files (*.sdp);;All files (*)")
        if path:
            with open(path) as f:
                self.edit.setPlainText(f.read())


class AncMonitor(QDialog):
    def __init__(self, parent, engine, sid):
        super().__init__(parent)
        self.engine, self.sid = engine, sid
        s = engine.get(sid)
        self.setWindowTitle(f"Ancillary monitor – {s.label}")
        self.resize(720, 460)
        v = QVBoxLayout(self)
        self.tc = QLabel("--:--:--:--")
        f = QFont("monospace")
        f.setPointSize(36)
        f.setBold(True)
        self.tc.setFont(f)
        self.tc.setAlignment(Qt.AlignCenter)
        self.stats = QLabel()
        self.text = QLabel()
        self.log = QListWidget()
        self.log.setFont(QFont("monospace"))
        v.addWidget(self.tc)
        v.addWidget(self.stats)
        v.addWidget(self.text)
        v.addWidget(self.log, 1)
        self.timer = QTimer(self, interval=100, timeout=self.refresh)
        self.timer.start()
        self._last_len = 0

    def refresh(self):
        s = self.engine.get(self.sid)
        a = s.anc if s else None
        if not a:
            self.stats.setText("Receiver not running (connect it first).")
            return
        self.tc.setText(a.last_tc or "--:--:--:--")
        age = time.time() - a.last_rx if a.last_rx else None
        dids = ", ".join(f"0x{d:02X}/0x{sd:02X}×{n}" for (d, sd), n in sorted(a.did_counts.items()))
        self.stats.setText(f"From {a.sender or '–'} · packets {a.packets} · lost {a.lost} · errors {a.errors} · "
                           f"{'last packet %.1fs ago' % age if age is not None else 'no packets yet'}\nDID/SDID seen: {dids or '–'}")
        self.text.setText(f"User text: {a.last_text!r}" if a.last_text else "")
        lines = list(a.log)[-60:]
        if len(lines) and (len(lines) != self._last_len or self.log.count() == 0 or self.log.item(self.log.count() - 1).text() != lines[-1]):
            self.log.clear()
            self.log.addItems(lines)
            self.log.scrollToBottom()
            self._last_len = len(lines)


class AddressDialog(QDialog):
    """Multicast address/port of a media source's sender (its format is edited in the Media tab)."""

    def __init__(self, parent, stream):
        super().__init__(parent)
        self.setWindowTitle(f"Edit {stream.label}")
        f = QFormLayout(self)
        self.dest_ip = QLineEdit(stream.dest_ip)
        self.port = QSpinBox(minimum=1024, maximum=65535, value=stream.dest_port)
        f.addRow("Multicast address", self.dest_ip)
        f.addRow("UDP port", self.port)
        f.addRow(QLabel("Format, codec and source are set in the Media tab."))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)


def is_multicast(ip):
    try:
        return 224 <= int(ip.split(".")[0]) <= 239 and len(ip.split(".")) == 4
    except ValueError:
        return False


class StreamsTab(QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.engine = studio.engine
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.buttons = {}
        for key, text in [("add_tx", "Add sender…"), ("add_rx", "Add receiver…"), ("edit", "Edit…"),
                          ("toggle", "Enable / disable"), ("sdp", "Show SDP"), ("connect", "Connect from SDP…"),
                          ("disconnect", "Disconnect"), ("monitor", "Monitor / view…"), ("remove", "Remove")]:
            b = QPushButton(text)
            b.clicked.connect(getattr(self, "do_" + key))
            bar.addWidget(b)
            self.buttons[key] = b
        bar.addStretch(1)
        v.addLayout(bar)
        self.table = make_table(["Direction", "Essence", "Label", "Format", "Address", "Status", "Dropped",
                                 "Network stats"], resizable=True)
        self.table.horizontalHeaderItem(6).setToolTip(
            "RTP packets missing from the sequence since the stream (re)started, with the share of all\n"
            "packets and, when it is happening now, the current rate per second. Audio streams and video\n"
            "receivers are counted; senders through multicast loopback on this machine.")
        self._loss_prev = {}       # stream id -> (time, lost)
        self._widths_restored = False
        self._save_widths = QTimer(self, singleShot=True, interval=800, timeout=self._store_widths)
        self.table.horizontalHeader().sectionResized.connect(lambda *_: self._save_widths.start())
        self.table.horizontalHeader().sectionMoved.connect(lambda *_: self._save_widths.start())
        self.table.horizontalHeaderItem(7).setToolTip(
            "Jitter: RFC 3550 interarrival jitter (p-p = spread of transit over the last second).\n"
            "Wander: peak-to-peak of the 1-second mean transit over the last 60 s.\n"
            "Drift: slope of that mean (ppm). Transit: arrival time minus the RTP timestamp's TAI time\n"
            "(network delay + clock offset; needs PTP). Senders are measured through multicast loopback.")
        self.table.itemSelectionChanged.connect(self._sync_buttons)
        self.table.doubleClicked.connect(self._double)
        v.addWidget(self.table)
        hint = QLabel("Audio senders appear as PipeWire outputs (\"Audio/Sink\") named after the label; play audio to them "
                      "from any app. Audio receivers appear as inputs. Map channels in the Channel Mapping tab. "
                      "Video senders (with their audio) come from media sources in the Media tab.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray")
        v.addWidget(hint)
        self.timer = QTimer(self, interval=1000, timeout=self.refresh)
        self.timer.start()
        self.refresh()

    def current(self):
        sid = selected_key(self.table)
        return self.engine.get(sid) if sid else None

    def refresh(self):
        rows, keys = [], []
        for s in sorted(self.engine.list(), key=lambda s: (s.kind != "sender", s.essence, s.label)):
            if s.essence == "audio":
                fmt = f"{s.d.get('channels', 2)} ch · {s.d.get('encoding', 'L24')} · 48 kHz · 1 ms"
            elif s.essence == "video":
                vfm = s.video_format()
                fmt = (f"{vfm.label} · {'JPEG XS' if s.d.get('codec') == 'jxsv' else 'uncompressed'} · "
                       f"{s.mbps():,.0f} Mbit/s") if vfm else "–"
            else:
                fmt = f"{s.d.get('anc_rate', '?')} fps · ATC" if s.kind == "sender" else "RFC 8331"
            if s.kind == "sender":
                addr = f"{s.dest_ip}:{s.dest_port}"
            else:
                addr = f"{s.d.get('multicast_ip')}:{s.d.get('port')}" if s.d.get("multicast_ip") else "–"
            rows.append(["Sender" if s.kind == "sender" else "Receiver", ESS_LABEL[s.essence], s.label, fmt, addr,
                         self.engine.status_text(s), self._dropped(s), self.engine.stats_text(s, loss=False)])
            keys.append(s.id)
        set_rows(self.table, rows, keys)
        if not self._widths_restored and rows:
            self._restore_widths()
        self._sync_buttons()

    def _dropped(self, s):
        """'12 (0.04%) · 3/s now' for the Dropped column."""
        res = self.engine.loss(s)
        if res is None:
            self._loss_prev.pop(s.id, None)
            return "–"
        packets, lost = res
        now = time.monotonic()
        prev = self._loss_prev.get(s.id)
        self._loss_prev[s.id] = (now, lost)
        total = packets + lost
        text = f"{lost:,}" + (f" ({100 * lost / total:.2f}%)" if total else "")
        if prev and lost > prev[1] and now > prev[0]:
            text += f" · {(lost - prev[1]) / (now - prev[0]):,.0f}/s now"
        return text

    # column widths and order, kept in the config
    def _restore_widths(self):
        self._widths_restored = True
        h = self.table.horizontalHeader()
        saved = (self.studio.cfg.data.get("ui") or {}).get("streams_columns") or {}
        widths, order = saved.get("widths") or [], saved.get("order") or []
        if len(widths) == h.count():
            for i, w in enumerate(widths[:-1]):
                h.resizeSection(i, max(40, int(w)))
        else:
            self.table.resizeColumnsToContents()
            for i in range(h.count() - 1):
                h.resizeSection(i, min(h.sectionSize(i) + 12, 360))
            h.resizeSection(6, max(h.sectionSize(6), 190))     # room for "… · n/s now"
        if sorted(order) == list(range(h.count())):
            for visual, logical in enumerate(order):
                h.moveSection(h.visualIndex(logical), visual)

    def _store_widths(self):
        if not self._widths_restored:
            return
        h = self.table.horizontalHeader()
        cfg = self.studio.cfg
        with cfg.lock:
            cfg.data.setdefault("ui", {})["streams_columns"] = {
                "widths": [h.sectionSize(i) for i in range(h.count())],
                "order": [h.logicalIndex(v) for v in range(h.count())]}
            cfg.save()

    def _sync_buttons(self):
        s = self.current()
        b = self.buttons
        b["edit"].setEnabled(bool(s and s.kind == "sender"))
        b["add_tx"].setToolTip("Audio or ancillary sender. Video senders: Media tab → Add source.")
        for k in ("toggle", "remove"):
            b[k].setEnabled(s is not None)
        b["sdp"].setEnabled(bool(s and (s.kind == "sender" or s.d.get("sdp"))))
        b["connect"].setEnabled(bool(s and s.kind == "receiver"))
        b["disconnect"].setEnabled(bool(s and s.kind == "receiver" and s.d.get("multicast_ip")))
        b["monitor"].setEnabled(bool(s and s.kind == "receiver" and s.essence in ("anc", "video")))

    def _double(self):
        s = self.current()
        if not s:
            return
        if s.kind == "sender":
            self.do_edit()
        elif s.essence == "anc" or (s.essence == "video" and s.d.get("multicast_ip")):
            self.do_monitor()
        else:
            self.do_connect()

    # ------------------------------------------------------------ actions
    def do_add_tx(self):
        d = SenderDialog(self, self.engine)
        if d.exec():
            v = d.values()
            if not is_multicast(v["dest_ip"]):
                return error(self, "Destination must be a multicast address (224.0.0.0 – 239.255.255.255).")
            ess = v.pop("essence")
            label = v.pop("label")
            self.engine.add_sender(ess, label, **v)
            self.refresh()

    def do_add_rx(self):
        d = ReceiverDialog(self)
        if d.exec():
            self.engine.add_receiver(d.essence.currentData(), d.label.text() or d.label.placeholderText())
            self.refresh()

    def do_edit(self):
        s = self.current()
        if not s or s.kind != "sender":
            return
        if s.group:
            d = AddressDialog(self, s)
            if d.exec():
                if not is_multicast(d.dest_ip.text().strip()):
                    return error(self, "Destination must be a multicast address (224.0.0.0 – 239.255.255.255).")
                self.engine.update(s.id, dest_ip=d.dest_ip.text().strip(), dest_port=d.port.value())
            return
        d = SenderDialog(self, self.engine, s)
        if d.exec():
            v = d.values()
            changes = {"label": v["label"], "dest_ip": v["dest_ip"], "dest_port": v["dest_port"]}
            if s.essence == "audio":
                changes.update(channels=v["channels"], encoding=v["encoding"], channel_names=None)
            else:
                changes.update(anc_rate=v["anc_rate"], anc_text=v["anc_text"])
            self.engine.update(s.id, **changes)

    def do_toggle(self):
        s = self.current()
        if s:
            self.engine.update(s.id, enabled=not s.d.get("enabled", True))

    def _connect_warn(self, s, sdp):
        """For video: warn when the stream won't fit this computer's link."""
        if s.essence != "video":
            return True
        from ..media import formats as vf
        from ..sdp import parse_sdp
        try:
            info = parse_sdp(sdp)
            fmt = vf.format_from_sdp(info)
        except (ValueError, KeyError):
            return True
        need = fmt.mbps("raw" if (info["encoding"] or "").lower() == "raw" else "jxsv")
        link = self.engine.link_mbps()
        if link and need > link * 0.9:
            from PySide6.QtWidgets import QMessageBox
            return QMessageBox.question(
                self, "Not enough bandwidth",
                f"This video needs {need:,.0f} Mbit/s but {self.studio.cfg['interface']} is a {link:,} Mbit/s link: "
                f"it will arrive broken (or swamp the link).\n\nConnect anyway?") == QMessageBox.Yes
        return True

    def do_sdp(self):
        s = self.current()
        if not s:
            return
        text = self.engine.sender_sdp(s.id) if s.kind == "sender" else s.d.get("sdp", "")
        SdpDialog(self, f"SDP – {s.label}", text).exec()

    def do_connect(self):
        s = self.current()
        if not s or s.kind != "receiver":
            return
        d = SdpDialog(self, f"Connect {s.label}", s.d.get("sdp") or "", editable=True, engine=self.engine)
        if d.exec():
            if not self._connect_warn(s, d.edit.toPlainText()):
                return
            try:
                self.engine.connect_receiver(s.id, d.edit.toPlainText())
            except (ValueError, KeyError, IndexError) as e:
                error(self, f"Cannot use this SDP: {e}")

    def do_disconnect(self):
        s = self.current()
        if s:
            self.engine.disconnect_receiver(s.id)

    def do_monitor(self):
        s = self.current()
        if s and s.essence == "anc" and s.kind == "receiver":
            AncMonitor(self, self.engine, s.id).show()
        elif s and s.essence == "video" and s.kind == "receiver":
            from .media import VideoWindow
            VideoWindow.show_for(self.engine, s.id)

    def do_remove(self):
        s = self.current()
        if s:
            if s.group:
                from PySide6.QtWidgets import QMessageBox
                g = self.engine.groups.get(s.group)
                if QMessageBox.question(self, "Remove", f"This sender belongs to the media source "
                                        f"“{g.label if g else '?'}”. Remove the source and all its senders?") != QMessageBox.Yes:
                    return
            self.engine.remove(s.id)
            self.refresh()
