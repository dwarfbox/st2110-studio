"""Media tab: media sources and players on this computer or on a media server (e.g. the Docker
image), their libraries, and "Watch / listen here"; plus the video viewer window."""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QBrush, QImage, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QPushButton, QSlider, QSplitter, QVBoxLayout,
                               QWidget)

from ..media import formats as vf
from ..media.library import AUDIO_EXT, VIDEO_EXT
from ..media.worker_shm import read_frame
from ..nmos_node import MEDIA_SERVICE
from .common import error, make_table, run_async, selected_key, set_rows

TYPE_LABEL = {"player": "Media player (files)", "test": "Test pattern + 1 kHz tone",
              "screen": "Screen capture", "webcam": "Webcam / capture card"}
AUDIO_FROM_LABEL = {"computer": "This computer's sound (what's playing)", "mic": "Default microphone / input",
                    "none": "Nothing (silence)"}


def mbps_text(v):
    return f"{v / 1000:.2f} Gbit/s" if v >= 1000 else f"{v:.0f} Mbit/s" if v >= 10 else f"{v:.1f} Mbit/s"


class Api:
    """Client for a node's /x-st2110/media/v1 API."""

    def __init__(self, base):
        self.base = base.rstrip("/")

    def call(self, method, path, body=None, timeout=6):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                t = r.read()
                return json.loads(t) if t else None
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error")
            except ValueError:
                msg = None
            raise RuntimeError(msg or f"HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"cannot reach {self.base}: {e.reason}") from None


def fetch_text(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode()


# ====================================================================== video viewer
class VideoWindow(QWidget):
    """Shows a video receiver's frames (the receiver worker writes them to shared memory)."""
    open_windows = {}

    @classmethod
    def show_for(cls, engine, sid):
        w = cls.open_windows.get(sid)
        if w is None:
            w = cls(engine, sid)
            cls.open_windows[sid] = w
        w.show()
        w.raise_()
        w.activateWindow()
        return w

    def __init__(self, engine, sid):
        super().__init__(None, Qt.Window)
        self.engine, self.sid = engine, sid
        self.resize(960, 560)
        self.setMinimumSize(320, 200)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        self.view = QLabel(alignment=Qt.AlignCenter)
        self.view.setStyleSheet("background: black; color: #aaa")
        self.view.setMinimumSize(1, 1)
        v.addWidget(self.view, 1)
        self.info = QLabel()
        self.info.setContentsMargins(8, 2, 8, 4)
        v.addWidget(self.info)
        self.last_seq = 0
        self.img = None
        self.timer = QTimer(self, interval=20, timeout=self.tick)
        self.timer.start()

    def tick(self):
        s = self.engine.get(self.sid)
        if not s:
            self.close()
            return
        self.setWindowTitle(f"{s.label} – ST2110 Studio")
        fmt = s.video_format()
        status = self.engine.status_text(s)
        if s.shm is None:
            self.view.setText("Not receiving: connect this receiver to a video sender.")
            self.info.setText(status)
            return
        fr = read_frame(s.shm.buf)
        if fr and fr[0] != self.last_seq:
            seq, w, h, stride, fps, data = fr
            self.last_seq = seq
            self.img = QImage(data, w, h, stride, QImage.Format_RGB32).copy()
            self._paint()
        elif not fr:
            self.view.setText("Waiting for video…")
        src = f"{fmt.label} {'JPEG XS' if s.d.get('codec') == 'jxsv' else 'ST 2110-20'}" if fmt else ""
        self.info.setText(f"{src} · {s.d.get('multicast_ip')}:{s.d.get('port')} · {status}")

    def _paint(self):
        if self.img is not None:
            self.view.setPixmap(QPixmap.fromImage(self.img).scaled(self.view.size(), Qt.KeepAspectRatio,
                                                                   Qt.SmoothTransformation))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._paint()

    def closeEvent(self, e):
        self.timer.stop()
        VideoWindow.open_windows.pop(self.sid, None)
        super().closeEvent(e)


# ====================================================================== source dialog
class SourceDialog(QDialog):
    def __init__(self, parent, api, local, src=None):
        super().__init__(parent)
        self.setWindowTitle(f"Edit {src['label']}" if src else "Add media source")
        self.api, self.local, self.src = api, local, src
        self.setMinimumWidth(560)
        self.formats = api.call("GET", "/formats")
        self.caps = api.call("GET", "/capabilities")
        f = QFormLayout(self)
        self.label = QLineEdit(src["label"] if src else "")
        self.label.setPlaceholderText("Player")
        self.type = QComboBox()
        for k, text in TYPE_LABEL.items():
            ok = self.caps.get(k, {"available": True}).get("available", True) if k in ("screen", "webcam") else True
            if k in ("screen", "webcam") and not local:
                ok = ok and k == "webcam"
            self.type.addItem(text if ok else f"{text} (unavailable)", k)
            if not ok:
                self.type.model().item(self.type.count() - 1).setEnabled(False)
        self.device = QComboBox(editable=True)
        devs = vf.v4l2_devices() if local else []
        for path, name in devs:
            self.device.addItem(f"{name} ({path})", path)
        if not devs:
            self.device.addItem("/dev/video0", "/dev/video0")
        self.video = QCheckBox("Send video")
        self.fmt = QComboBox()
        jxs_ok = self.caps.get("jxs", {}).get("available")
        for x in self.formats["formats"]:
            extra = f"  (JPEG XS {mbps_text(x['jxs_mbps'])})" if jxs_ok else ""
            self.fmt.addItem(f"{x['label']}  —  {mbps_text(x['raw_mbps'])}{extra}", x["id"])
        self.codec = QComboBox()
        self.codec.addItem("ST 2110-20 uncompressed", "raw")
        self.codec.addItem("ST 2110-22 JPEG XS", "jxsv")
        jxs = self.caps.get("jxs", {})
        if not jxs.get("available"):
            self.codec.model().item(1).setEnabled(False)
            self.codec.setItemText(1, "ST 2110-22 JPEG XS (not installed)")
            self.codec.setToolTip(jxs.get("reason", ""))
        self.bw = QLabel(wordWrap=True)
        self.audio = QCheckBox("Send audio")
        self.channels = QComboBox()
        for n in (1, 2, 4, 6, 8):
            self.channels.addItem(str(n), n)
        self.audio_from = QComboBox()
        for k, text in AUDIO_FROM_LABEL.items():
            self.audio_from.addItem(text, k)
        self.audio_from.setToolTip("Where a screen capture or webcam source gets its sound")
        f.addRow("Name", self.label)
        f.addRow("Source", self.type)
        f.addRow("Device", self.device)
        f.addRow("Video", self.video)
        f.addRow("Format", self.fmt)
        f.addRow("Codec", self.codec)
        f.addRow("", self.bw)
        f.addRow("Audio", self.audio)
        f.addRow("Channels", self.channels)
        f.addRow("Audio from", self.audio_from)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        f.addRow(bb)
        # initial values
        link, used = self.formats.get("link_mbps"), self.formats.get("used_mbps", 0)
        if src:
            self.type.setCurrentIndex(max(0, self.type.findData(src["type"])))
            self.video.setChecked(bool(src.get("video")))
            self.audio.setChecked(bool(src.get("audio")))
            self.video.setEnabled(False)
            self.audio.setEnabled(False)
            if src.get("video"):
                self.fmt.setCurrentIndex(max(0, self.fmt.findData(src["video"]["format"])))
                self.codec.setCurrentIndex(max(0, self.codec.findData(src["video"]["codec"])))
                used -= src["video"]["mbps"]
            if src.get("audio"):
                self.channels.setCurrentIndex(max(0, self.channels.findData(src["audio"]["channels"])))
            self.audio_from.setCurrentIndex(max(0, self.audio_from.findData(
                src.get("audio_from") or ("computer" if src["type"] == "screen" else "none"))))
            if src.get("device"):
                i = self.device.findData(src["device"])
                if i < 0:
                    self.device.addItem(src["device"], src["device"])
                    i = self.device.count() - 1
                self.device.setCurrentIndex(i)
        else:
            self.video.setChecked(True)
            self.audio.setChecked(True)
            self.channels.setCurrentIndex(1)
            pick = self.formats["default"]
            if link:
                fits = [x for x in self.formats["formats"] if x["raw_mbps"] <= link * 0.9 - used]
                pick = fits[-1]["id"] if fits else self.formats["formats"][0]["id"]
            self.fmt.setCurrentIndex(max(0, self.fmt.findData(pick)))
        self.others = used
        self.type.currentIndexChanged.connect(self._default_audio_from)
        if not src:
            self._default_audio_from()
        for w in (self.type, self.fmt, self.codec):
            w.currentIndexChanged.connect(self._sync)
        for w in (self.video, self.audio):
            w.toggled.connect(self._sync)
        self._sync()

    def _default_audio_from(self):
        t = self.type.currentData()
        if t in ("screen", "webcam"):
            self.audio_from.setCurrentIndex(self.audio_from.findData("computer" if t == "screen" else "none"))

    def _sync(self):
        f = self.layout()
        f.setRowVisible(self.device, self.type.currentData() == "webcam")
        f.setRowVisible(self.audio_from, self.audio.isChecked() and self.type.currentData() in ("screen", "webcam"))
        for w in (self.fmt, self.codec, self.bw):
            f.setRowVisible(w, self.video.isChecked())
        f.setRowVisible(self.channels, self.audio.isChecked())
        x = next((x for x in self.formats["formats"] if x["id"] == self.fmt.currentData()), None)
        if not x:
            return
        need = x["raw_mbps"] if self.codec.currentData() == "raw" else x["jxs_mbps"]
        link = self.formats.get("link_mbps")
        text = f"Needs {mbps_text(need)} on the network."
        bad = False
        if link:
            free = link * 0.9 - self.others
            text += f" {self.formats['interface']} is a {mbps_text(link)} link"
            text += f", {mbps_text(self.others)} already used." if self.others > 1 else "."
            if need > free:
                bad = True
                text += " This will not fit: pick a smaller format."
        self.bw.setText(text)
        self.bw.setStyleSheet("color: #c23434" if bad else "color: gray")

    def body(self):
        src = {"type": self.type.currentData()}
        if src["type"] == "webcam":
            src["device"] = self.device.currentData() or self.device.currentText()
        if src["type"] in ("screen", "webcam"):
            src["audio_from"] = self.audio_from.currentData()
        video = {"format": self.fmt.currentData(), "codec": self.codec.currentData()} if self.video.isChecked() else None
        audio = {"channels": self.channels.currentData()} if self.audio.isChecked() else None
        return {"label": self.label.text().strip() or "Player", "source": src, "video": video, "audio": audio}


# ====================================================================== media tab
class MediaTab(QWidget):
    def __init__(self, studio):
        super().__init__()
        self.studio = studio
        self.engine = studio.engine
        self.local_api = Api(f"http://127.0.0.1:{studio.server.port}/x-st2110/media/v1")
        self.api = self.local_api
        self.local = True
        self.sources = []
        self.lib = None
        self.path = ""
        self._busy = False
        self._seeking = False

        v = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("Media server:"))
        self.server = QComboBox()
        self.server.setMinimumWidth(320)
        self.server.currentIndexChanged.connect(self._server_changed)
        top.addWidget(self.server)
        b = QPushButton("Find servers")
        b.clicked.connect(self.discover)
        top.addWidget(b)
        b = QPushButton("Add server URL…")
        b.clicked.connect(self.add_url)
        top.addWidget(b)
        self.web = QPushButton("Open web UI")
        self.web.clicked.connect(self.open_web)
        top.addWidget(self.web)
        top.addStretch(1)
        v.addLayout(top)

        split = QSplitter(Qt.Horizontal)
        v.addWidget(split, 1)

        # ---------------- left: sources + player
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        bar = QHBoxLayout()
        self.btn = {}
        for key, text in [("add", "Add source…"), ("edit", "Edit…"), ("toggle", "Enable / disable"),
                          ("remove", "Remove"), ("watch", "Watch / listen here")]:
            bt = QPushButton(text)
            bt.clicked.connect(getattr(self, "do_" + key))
            bar.addWidget(bt)
            self.btn[key] = bt
        self.btn["watch"].setToolTip("Connect this computer's receivers to the source's senders, open the video and "
                                     "play the sound on the default output")
        bar.addStretch(1)
        lv.addLayout(bar)
        self.table = make_table(["Name", "Source", "Video", "Audio", "Status"], stretch_col=4)
        self.table.itemSelectionChanged.connect(self._selection)
        lv.addWidget(self.table, 2)

        self.player = QGroupBox("Player")
        pv = QVBoxLayout(self.player)
        trg = QHBoxLayout()
        lab = QLabel("Playing on:")
        lf = lab.font()
        lf.setBold(True)
        lab.setFont(lf)
        self.target = QComboBox()
        self.target.setMinimumWidth(260)
        self.target.setToolTip("The media source the player controls and the library plays to. "
                               "Selecting a source in the table above picks it here too.")
        self.target.activated.connect(self._target_chosen)
        self.target_info = QLabel()
        self.target_info.setStyleSheet("color: gray")
        trg.addWidget(lab)
        trg.addWidget(self.target)
        trg.addWidget(self.target_info, 1)
        pv.addLayout(trg)
        self.now = QLabel("–")
        f = self.now.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        self.now.setFont(f)
        pv.addWidget(self.now)
        prow = QHBoxLayout()
        self.pos = QLabel("0:00")
        self.slider = QSlider(Qt.Horizontal)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_seeking", True))
        self.slider.sliderReleased.connect(self._seek)
        self.dur = QLabel("0:00")
        prow.addWidget(self.pos)
        prow.addWidget(self.slider, 1)
        prow.addWidget(self.dur)
        pv.addLayout(prow)
        trow = QHBoxLayout()
        self.pbtn = {}
        for key, text in [("prev", "⏮"), ("play", "▶"), ("stop", "⏹"), ("next", "⏭")]:
            bt = QPushButton(text)
            bt.setFixedWidth(48)
            bt.clicked.connect(lambda _=False, k=key: self.cmd({"cmd": self._play_cmd() if k == "play" else k}))
            trow.addWidget(bt)
            self.pbtn[key] = bt
        trow.addStretch(1)
        self.repeat = QPushButton("Repeat: all")
        self.repeat.clicked.connect(self._cycle_repeat)
        self.shuffle = QPushButton("Shuffle", checkable=True)
        self.shuffle.clicked.connect(lambda c: self.cmd({"cmd": "mode", "shuffle": c}))
        self.autoplay = QPushButton("Autoplay", checkable=True)
        self.autoplay.setToolTip("When the queue runs out, carry on with the next file in the same folder "
                                 "(music after music, video after video)")
        self.autoplay.clicked.connect(lambda c: self.cmd({"cmd": "mode", "autoplay_folder": c}))
        self.addfiles = QPushButton("Add files…")
        self.addfiles.clicked.connect(self.add_files)
        clear = QPushButton("Clear")
        clear.clicked.connect(lambda: self.cmd({"cmd": "clear"}))
        for w in (self.repeat, self.shuffle, self.autoplay, self.addfiles, clear):
            trow.addWidget(w)
        pv.addLayout(trow)
        self.queue = QListWidget()
        self.queue.itemDoubleClicked.connect(lambda it: self.cmd({"cmd": "jump", "index": self.queue.row(it)}))
        pv.addWidget(self.queue, 1)
        qrow = QHBoxLayout()
        rm = QPushButton("Remove from queue")
        rm.clicked.connect(lambda: self.queue.currentRow() >= 0 and self.cmd({"cmd": "remove", "index": self.queue.currentRow()}))
        qrow.addWidget(QLabel("Double-click a track to play it."))
        qrow.addStretch(1)
        qrow.addWidget(rm)
        pv.addLayout(qrow)
        lv.addWidget(self.player, 3)
        split.addWidget(left)

        # ---------------- right: library
        right = QGroupBox("Library")
        rv = QVBoxLayout(right)
        lrow = QHBoxLayout()
        self.libs = QComboBox()
        self.libs.currentIndexChanged.connect(lambda: self.browse(""))
        self.search = QLineEdit(placeholderText="Search files")
        self.search.returnPressed.connect(self.do_search)
        lrow.addWidget(self.libs, 1)
        lrow.addWidget(self.search, 1)
        rv.addLayout(lrow)
        self.crumb = QLabel()
        rv.addWidget(self.crumb)
        self.files = QListWidget()
        self.files.itemDoubleClicked.connect(self._file_double)
        rv.addWidget(self.files, 1)
        brow = QHBoxLayout()
        up = QPushButton("Up")
        up.clicked.connect(lambda: self.browse(os.path.dirname(self.path)))
        play = self.lib_play = QPushButton("▶ Play now")
        play.clicked.connect(lambda: self.queue_selected("load"))
        add = self.lib_add = QPushButton("+ Add to queue")
        add.clicked.connect(lambda: self.queue_selected("enqueue"))
        for w in (up, play, add):
            brow.addWidget(w)
        self.lib_target = QLabel()
        self.lib_target.setTextFormat(Qt.RichText)
        rv.addWidget(self.lib_target)
        rv.addLayout(brow)
        self.libhint = QLabel(wordWrap=True)
        self.libhint.setStyleSheet("color: gray")
        rv.addWidget(self.libhint)
        split.addWidget(right)
        split.setSizes([700, 420])

        self.servers = []          # [(label, base_url, local)]
        self._fill_servers()
        self.timer = QTimer(self, interval=1000, timeout=self.refresh)
        self.timer.start()
        QTimer.singleShot(1500, self.discover)

    # ------------------------------------------------------------ servers
    def _fill_servers(self, found=()):
        cur = self.server.currentData()
        self.servers = [("This computer", self.local_api.base, True)]
        self.servers += [(label, url, False) for label, url in found]
        for url in self.studio.cfg.data.get("media_servers", []):
            if url not in [s[1] for s in self.servers]:
                self.servers.append((url, url, False))
        self.server.blockSignals(True)
        self.server.clear()
        for label, url, _ in self.servers:
            self.server.addItem(label if label == "This computer" else f"{label}  ({urllib.parse.urlparse(url).netloc})", url)
        i = self.server.findData(cur) if cur else 0
        self.server.setCurrentIndex(max(0, i))
        self.server.blockSignals(False)
        self._server_changed()

    def discover(self):
        q = self.studio.query_url()
        if not q:
            return
        me = self.studio.cfg["node"]["id"]

        def find():
            nodes = json.loads(fetch_text(f"{q}/x-nmos/query/v1.3/nodes"))
            out = []
            for n in nodes:
                if n.get("id") == me:
                    continue
                for svc in n.get("services", []):
                    if svc.get("type") == MEDIA_SERVICE:
                        out.append((n.get("label") or n.get("id"), svc["href"]))
            return out
        run_async(find, on_done=self._fill_servers, on_error=lambda m: None)

    def add_url(self):
        url, ok = QInputDialog.getText(self, "Add media server", "Server address (e.g. http://unraid:8870):")
        if not ok or not url.strip():
            return
        url = url.strip().rstrip("/")
        if "://" not in url:
            url = "http://" + url
        if "/x-st2110/" not in url:
            url += "/x-st2110/media/v1"
        lst = self.studio.cfg.data.setdefault("media_servers", [])
        if url not in lst:
            lst.append(url)
            self.studio.cfg.save()
        self._fill_servers()
        self.server.setCurrentIndex(max(0, self.server.findData(url)))

    def open_web(self):
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        base = self.api.base.split("/x-st2110/")[0]
        QDesktopServices.openUrl(QUrl(base + "/ui"))

    def _server_changed(self):
        url = self.server.currentData()
        entry = next((s for s in self.servers if s[1] == url), None)
        if not entry:
            return
        self.local = entry[2]
        self.api = self.local_api if self.local else Api(url)
        self.addfiles.setVisible(self.local)
        self.sources = []
        self.table.setRowCount(0)
        self.lib = None
        self.load_libs()
        self.refresh()

    # ------------------------------------------------------------ data
    def refresh(self):
        if self._busy or not self.isVisible():
            return
        self._busy = True
        api = self.api

        def done(res):
            self._busy = False
            if api is self.api:
                self.sources = res
                self._render()

        def fail(msg):
            self._busy = False
            if api is self.api:
                self.table.setRowCount(0)
                self.sources = []
                self.now.setText(f"Server not reachable: {msg}")
        run_async(lambda: api.call("GET", "/sources"), on_done=done, on_error=fail)

    def current(self):
        gid = selected_key(self.table)
        return next((s for s in self.sources if s["id"] == gid), None)

    def _render(self):
        rows, keys = [], []
        for s in self.sources:
            v, a = s.get("video"), s.get("audio")
            rows.append([s["label"], TYPE_LABEL.get(s["type"], s["type"]),
                         f"{v['format_label']} {'JPEG XS' if v['codec'] == 'jxsv' else ''} · {mbps_text(v['mbps'])} · {v['dest_ip']}" if v else "–",
                         f"{a['channels']} ch {a['encoding']} · {a['dest_ip']}" if a else "–",
                         s["status"]])
            keys.append(s["id"])
        set_rows(self.table, rows, keys)
        if self.table.rowCount() and not selected_key(self.table):
            want = self._remembered()
            row = next((i for i, s in enumerate(self.sources) if s["id"] == want), None)
            if row is None:
                row = next((i for i, s in enumerate(self.sources) if s["type"] == "player"), 0)
            self.table.selectRow(row)
        self._fill_targets()
        self._selection()

    # which source the player controls: one choice, shown in the table, the chooser and the buttons
    def _remembered(self):
        return (self.studio.cfg.data.get("media_selected") or {}).get(self.api.base)

    def _remember(self, gid):
        sel = self.studio.cfg.data.setdefault("media_selected", {})
        if gid and sel.get(self.api.base) != gid:
            sel[self.api.base] = gid
            self.studio.cfg.save()

    @staticmethod
    def _source_icon(s):
        return "🎬" if s.get("video") else "♪"

    def _fill_targets(self):
        players = [s for s in self.sources if s.get("player")]
        items = [(f"{self._source_icon(s)}  {s['label']}", s["id"]) for s in players]
        if [(self.target.itemText(i), self.target.itemData(i)) for i in range(self.target.count())] != items:
            self.target.blockSignals(True)
            self.target.clear()
            for text, gid in items:
                self.target.addItem(text, gid)
            self.target.blockSignals(False)
        cur = self.current()
        i = self.target.findData(cur["id"]) if cur else -1
        self.target.blockSignals(True)
        self.target.setCurrentIndex(i)
        self.target.blockSignals(False)
        self.target.setPlaceholderText("— pick a player —" if players else "no players: “Add source…”")

    def _target_chosen(self, idx):
        gid = self.target.itemData(idx)
        for r in range(self.table.rowCount()):
            if self.table.item(r, 0) and self.table.item(r, 0).data(Qt.UserRole) == gid:
                self.table.selectRow(r)
                break

    def _selection(self):
        s = self.current()
        for k in ("edit", "toggle", "remove", "watch"):
            self.btn[k].setEnabled(s is not None)
        if s:
            self._remember(s["id"])
            i = self.target.findData(s["id"])
            if i != self.target.currentIndex():
                self.target.blockSignals(True)
                self.target.setCurrentIndex(i)
                self.target.blockSignals(False)
        p = s.get("player") if s else None
        for w in (self.now, self.slider, self.queue, *self.pbtn.values(), self.repeat, self.shuffle,
                  self.autoplay, self.addfiles):
            w.setEnabled(p is not None)
        name = s["label"] if p else None
        import html as _html
        self.lib_target.setText(f"Plays on: <b>{_html.escape(name)}</b>" if name
                                else "<span style='color:gray'>Plays on: pick a player under “Playing on”</span>")
        self.lib_play.setEnabled(p is not None)
        self.lib_add.setEnabled(p is not None)
        if not p:
            self.player.setTitle("Player")
            self.target_info.setText("")
            self.now.setText("“" + s["label"] + "” isn't a media player: pick one above" if s
                             else "No media sources yet: click “Add source…”")
            self.queue.clear()
            return
        self.player.setTitle(f"Player – {s['label']}")
        v, a = s.get("video"), s.get("audio")
        parts = []
        if v:
            parts.append(f"video {v['format_label']} → {v['dest_ip']}")
        if a:
            parts.append(f"audio {a['channels']} ch → {a['dest_ip']}")
        self.target_info.setText(" · ".join(parts))
        self.now.setText(p.get("title") or ("Nothing playing" if not p["queue"] else p["queue"][p["index"]].get("title", "")))
        if p.get("error"):
            self.now.setText(f"⚠ {p['error']}")
        playing = p["state"] == "playing"
        self.pbtn["play"].setText("⏸" if playing else "▶")
        dur = p.get("duration") or 0
        if not self._seeking:
            self.slider.setMaximum(int(dur * 10))
            self.slider.setValue(int((p.get("position") or 0) * 10))
        self.pos.setText(self._t(p.get("position")))
        self.dur.setText(self._t(dur))
        self.repeat.setText(f"Repeat: {p['repeat']}")
        self.shuffle.setChecked(bool(p.get("shuffle")))
        self.autoplay.setChecked(bool(p.get("autoplay_folder", True)))
        titles = [f"{i + 1}. {it.get('title') or os.path.basename(it.get('path', ''))}" for i, it in enumerate(p["queue"])]
        shown = [self.queue.item(i).text().removeprefix("▶ ").removeprefix("⏸ ") for i in range(self.queue.count())]
        if shown != titles:
            row = self.queue.currentRow()
            self.queue.clear()
            self.queue.addItems(titles)
            self.queue.setCurrentRow(min(row, len(titles) - 1))
        # the track that's playing (or paused) gets a soft tint, ▶ and bold, apart from the selection
        live = p["state"] in ("playing", "paused")
        tint = self.queue.palette().highlight().color()
        tint.setAlpha(55)
        for i in range(self.queue.count()):
            it = self.queue.item(i)
            now = live and i == p["index"]
            fnt = it.font()
            fnt.setBold(now)
            it.setFont(fnt)
            it.setBackground(QBrush(tint) if now else QBrush())
            base = titles[i]
            want = ("▶ " if p["state"] == "playing" else "⏸ ") + base if now else base
            if it.text() != want:
                it.setText(want)

    @staticmethod
    def _t(s):
        s = int(s or 0)
        return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"

    def _play_cmd(self):
        s = self.current()
        return "pause" if s and s.get("player", {}).get("state") == "playing" else "play"

    def _cycle_repeat(self):
        s = self.current()
        if s and s.get("player"):
            self.cmd({"cmd": "mode", "repeat": {"all": "one", "one": "off", "off": "all"}[s["player"]["repeat"]]})

    def _seek(self):
        self._seeking = False
        self.cmd({"cmd": "seek", "position": self.slider.value() / 10})

    def cmd(self, c):
        s = self.current()
        if not s:
            return
        api = self.api
        run_async(lambda: api.call("POST", f"/players/{s['id']}/command", c),
                  on_done=lambda _: self.refresh(), on_error=lambda m: error(self, m))

    # ------------------------------------------------------------ local files
    def add_files(self):
        s = self.current()
        if not (s and s.get("player") and self.local):
            return
        exts = " ".join(f"*{e}" for e in sorted(AUDIO_EXT | VIDEO_EXT))
        paths, _ = QFileDialog.getOpenFileNames(self, "Add media files", os.path.expanduser("~"),
                                                f"Media files ({exts});;All files (*)")
        if paths:
            items = [{"path": p, "title": os.path.splitext(os.path.basename(p))[0]} for p in paths]
            self.engine.player_command(s["id"], {"cmd": "enqueue", "items": items})
            QTimer.singleShot(300, self.refresh)

    # ------------------------------------------------------------ library
    def load_libs(self):
        api = self.api

        def done(libs):
            if api is not self.api:
                return
            self.libs.blockSignals(True)
            self.libs.clear()
            for lib in libs:
                self.libs.addItem(lib["name"] + ("" if lib["available"] else " (missing)"), lib["name"])
            self.libs.blockSignals(False)
            if libs:
                self.libhint.setText("Double-click a folder to open it; select files or folders and use Play / Add.")
                self.browse("")
            else:
                self.files.clear()
                self.crumb.setText("")
                self.libhint.setText("No libraries on this server. On the Docker server, mount shares under /media. "
                                     "On this computer, use “Add files…” or add folders in the server's web UI "
                                     "(Settings → Libraries)." if not self.local else
                                     "No libraries on this computer: use “Add files…” on a player, or add library "
                                     "folders in the web UI (Settings → Libraries).")
        run_async(lambda: api.call("GET", "/libraries"), on_done=done, on_error=lambda m: self.libhint.setText(m))

    def browse(self, path):
        lib = self.libs.currentData()
        if not lib:
            return
        api = self.api
        self.search.clear()
        q = urllib.parse.urlencode({"library": lib, "path": path})

        def done(d):
            if api is not self.api:
                return
            self.path = d["path"]
            self.crumb.setText(f"{lib} / {d['path']}" if d["path"] else lib)
            self.files.clear()
            for x in d["dirs"]:
                it = QListWidgetItem(f"📁  {x['name']}")
                it.setData(Qt.UserRole, ("dir", lib, x["path"]))
                self.files.addItem(it)
            for x in d["files"]:
                icon = {"video": "🎬", "audio": "♪", "playlist": "☰"}.get(x["kind"], "")
                it = QListWidgetItem(f"{icon}  {x['name']}")
                it.setData(Qt.UserRole, ("file", lib, x["path"]))
                self.files.addItem(it)
        run_async(lambda: api.call("GET", f"/browse?{q}"), on_done=done, on_error=lambda m: error(self, m))

    def do_search(self):
        text = self.search.text().strip()
        if not text:
            return self.browse(self.path)
        api = self.api

        def done(res):
            self.files.clear()
            self.crumb.setText(f"{len(res)} results for “{text}”")
            for x in res:
                it = QListWidgetItem(f"{'🎬' if x['kind'] == 'video' else '♪'}  {x['name']}   ({x['library']})")
                it.setData(Qt.UserRole, ("file", x["library"], x["path"]))
                self.files.addItem(it)
        run_async(lambda: api.call("GET", "/search?" + urllib.parse.urlencode({"q": text})), on_done=done,
                  on_error=lambda m: error(self, m))

    def _file_double(self, it):
        kind, lib, path = it.data(Qt.UserRole)
        if kind == "dir":
            self.browse(path)
        else:
            self.queue_selected("load", [it])

    def queue_selected(self, how, items=None):
        s = self.current()
        if not (s and s.get("player")):
            return error(self, "Pick a media player under “Playing on” first (or add one with “Add source…”).")
        items = items or self.files.selectedItems()
        if not items:
            lib = self.libs.currentData()
            refs = [{"library": lib, "path": self.path}] if lib else []
        else:
            refs = [{"library": i.data(Qt.UserRole)[1], "path": i.data(Qt.UserRole)[2]} for i in items]
        if refs:
            self.cmd({"cmd": how, "items": refs, "index": 0})

    # ------------------------------------------------------------ sources
    def do_add(self):
        try:
            d = SourceDialog(self, self.api, self.local)
        except RuntimeError as e:
            return error(self, str(e))
        if d.exec():
            body = d.body()
            api = self.api
            run_async(lambda: api.call("POST", "/sources", body), on_done=lambda _: self.refresh(),
                      on_error=lambda m: error(self, m))

    def do_edit(self):
        s = self.current()
        if not s:
            return
        try:
            d = SourceDialog(self, self.api, self.local, s)
        except RuntimeError as e:
            return error(self, str(e))
        if d.exec():
            b = d.body()
            patch = {"label": b["label"], "video": b["video"], "audio": b["audio"]}
            if (b["source"]["type"] != s["type"] or b["source"].get("device") != s.get("device")
                    or b["source"].get("audio_from") != s.get("audio_from")):
                patch["source"] = b["source"]
            api = self.api
            run_async(lambda: api.call("PATCH", f"/sources/{s['id']}", patch), on_done=lambda _: self.refresh(),
                      on_error=lambda m: error(self, m))

    def do_toggle(self):
        s = self.current()
        if s:
            api = self.api
            run_async(lambda: api.call("PATCH", f"/sources/{s['id']}", {"enabled": not s["enabled"]}),
                      on_done=lambda _: self.refresh(), on_error=lambda m: error(self, m))

    def do_remove(self):
        s = self.current()
        if s and QMessageBox.question(self, "Remove source", f"Remove “{s['label']}” and its senders?") == QMessageBox.Yes:
            api = self.api
            run_async(lambda: api.call("DELETE", f"/sources/{s['id']}"), on_done=lambda _: self.refresh(),
                      on_error=lambda m: error(self, m))

    # ------------------------------------------------------------ watch / listen here
    def _monitor_receiver(self, essence, label):
        for r in self.engine.list("receiver", essence):
            if r.d.get("media_monitor"):
                return r
        r = self.engine.add_receiver(essence, label)
        self.engine.update(r.id, media_monitor=True)
        return r

    def do_watch(self):
        s = self.current()
        if not s:
            return
        v, a = s.get("video"), s.get("audio")
        link = self.engine.link_mbps()
        if v and link and v["mbps"] > link * 0.9:
            if QMessageBox.question(
                    self, "Not enough bandwidth",
                    f"This video needs {mbps_text(v['mbps'])} but {self.studio.cfg['interface']} is a "
                    f"{mbps_text(link)} link: it will arrive broken (or swamp the link).\n\nConnect anyway?") != QMessageBox.Yes:
                return
        local_base = self.local_api.base.split("/x-st2110/")[0]

        def fetch():
            out = {}
            for key, st in (("video", v), ("audio", a)):
                if st:
                    href = st["sdp_href"]
                    if self.local:       # our own senders: ask ourselves on loopback
                        href = local_base + href[href.index("/x-nmos/"):]
                    out[key] = (st["id"], fetch_text(href))
            return out

        def done(sdps):
            msgs = []
            try:
                if "video" in sdps:
                    if not vf.available("raw"):
                        raise ValueError(vf.why_unavailable("raw"))
                    rx = self._monitor_receiver("video", "Media monitor (video)")
                    self.engine.connect_receiver(rx.id, sdps["video"][1], sender_id=sdps["video"][0])
                    VideoWindow.show_for(self.engine, rx.id)
                    msgs.append("video")
                if "audio" in sdps and self.engine.audio:
                    rx = self._monitor_receiver("audio", "Media monitor (audio)")
                    self.engine.connect_receiver(rx.id, sdps["audio"][1], sender_id=sdps["audio"][0])
                    self._route_to_speakers(rx)
                    msgs.append("audio → default output")
            except (ValueError, KeyError, RuntimeError) as e:
                error(self, f"Cannot connect: {e}")
                return
            self.window().statusBar().showMessage(f"Watching {s['label']}: {', '.join(msgs)}", 6000)
        run_async(fetch, on_done=done, on_error=lambda m: error(self, f"Cannot fetch the SDP: {m}"))

    def _route_to_speakers(self, rx):
        is08 = self.studio.is08
        if not is08:
            return
        from ..is08 import LOCAL_OUT
        outs = is08.outputs()
        if LOCAL_OUT not in outs:
            return
        rid = f"rx-{is08._short(rx.id)}"
        n_out = len(outs[LOCAL_OUT]["channels"])
        n_in = rx.d.get("channels", 2)
        # route only as many outputs as the stream has channels (mono goes to both of a pair);
        # other output channels keep whatever is mapped to them
        count = min(n_out, max(n_in, 2 if n_in == 1 else n_in))
        action = {LOCAL_OUT: {str(i): {"input": rid, "channel_index": i % n_in} for i in range(count)}}
        try:
            is08.apply_action(action)
        except Exception as e:  # noqa: BLE001
            error(self, f"Audio connected but not routed to the speakers: {e}")
