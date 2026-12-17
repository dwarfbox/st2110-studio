"""Routing graph: the IS-08 channel map drawn as nodes and wires.

Inputs (ST 2110 receivers, audio senders other NMOS nodes advertise, and local audio inputs) sit on the left with one port per channel
on their right edge. Outputs (ST 2110 senders and the local audio output) sit on the right with
one port per channel on their left edge. Drag from a port to a port to route that channel. Each
output channel takes exactly one input channel, so a new wire into an output replaces the old one.

Every change goes through ChannelMapper.apply_action, the same path NMOS IS-08 controllers use,
so this view, the list view and remote controllers always agree. Node positions are kept in the
config under "graph_positions".
"""
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QGraphicsEllipseItem, QGraphicsItem, QGraphicsPathItem, QGraphicsRectItem,
                               QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsView, QMenu)

from .common import run_async

NODE_W = 230
HEADER_H = 42
ROW_H = 22
PORT_R = 6
COL_GAP = 300
ROW_GAP = 28

KIND_COLORS = {
    "rx": QColor(58, 123, 213),      # ST 2110 receivers (network in)
    "tx": QColor(76, 154, 42),       # ST 2110 senders (network out)
    "local": QColor(120, 128, 134),  # system default input/output
    "hw": QColor(142, 84, 176),      # hardware devices: sound cards, USB interfaces, Bluetooth
    "nmos": QColor(32, 150, 160),    # senders found through NMOS, not received here yet
}
WIRE = QColor(240, 138, 36)
WIRE_HOT = QColor(255, 200, 40)
GI = QGraphicsItem.GraphicsItemFlag
GC = QGraphicsItem.GraphicsItemChange


def _kind(io_id):
    if io_id.startswith("rx-"):
        return "rx"
    if io_id.startswith("tx-"):
        return "tx"
    if io_id.startswith(("hw-in-", "hw-out-", "hw-mon-")):
        return "hw"
    if io_id.startswith("nmos-"):
        return "nmos"
    return "local"


def _elide(text, font, width):
    return QFontMetrics(font).elidedText(text, Qt.ElideRight, int(width))


class Port(QGraphicsEllipseItem):
    """One channel connector. side 'src' = on an input node, 'dst' = on an output node."""

    def __init__(self, node, side, index, label, enabled):
        super().__init__(-PORT_R, -PORT_R, 2 * PORT_R, 2 * PORT_R, node)
        self.node, self.side, self.index, self.label, self.enabled = node, side, index, label, enabled
        self.wires = []
        self.setAcceptHoverEvents(enabled)
        self.setZValue(2)
        self._paint(False)
        tip = f"{node.title} · {label}"
        self.setToolTip(tip if enabled else f"{tip}\nNot available yet (stream not running).")

    def _paint(self, hot):
        color = KIND_COLORS[self.node.kind]
        if not self.enabled:
            self.setBrush(QBrush(Qt.NoBrush))
            self.setPen(QPen(QColor(150, 150, 150), 1.5))
            return
        self.setBrush(QBrush(WIRE_HOT if hot else color.lighter(115)))
        self.setPen(QPen(color.darker(150), 1.5))

    def hoverEnterEvent(self, e):
        self._paint(True)
        super().hoverEnterEvent(e)

    def hoverLeaveEvent(self, e):
        self._paint(False)
        super().hoverLeaveEvent(e)

    def anchor(self):
        return self.mapToScene(QPointF(0, 0))

    def accepts(self, other):
        return (isinstance(other, Port) and other is not self and other.enabled and self.enabled
                and other.side != self.side)


class Node(QGraphicsRectItem):
    def __init__(self, graph, io_id, info, side):
        n = max(1, len(info["channels"]))
        super().__init__(0, 0, NODE_W, HEADER_H + n * ROW_H + 8)
        self.graph, self.io_id, self.info, self.side = graph, io_id, info, side
        self.kind = _kind(io_id)
        self.title = info["name"]
        self.setFlags(GI.ItemIsMovable | GI.ItemIsSelectable | GI.ItemSendsGeometryChanges)
        self.setZValue(1)
        pal = graph.palette()
        self.setBrush(QBrush(pal.base().color()))
        self.setPen(QPen(KIND_COLORS[self.kind].darker(140), 1.5,
                         Qt.DashLine if self.kind == "nmos" else Qt.SolidLine))

        head = QGraphicsRectItem(0, 0, NODE_W, HEADER_H, self)
        head.setBrush(QBrush(KIND_COLORS[self.kind]))
        head.setPen(QPen(Qt.NoPen))
        f_title = QFont(graph.font())
        f_title.setBold(True)
        t = QGraphicsSimpleTextItem(_elide(self.title, f_title, NODE_W - 16), head)
        t.setFont(f_title)
        t.setBrush(QBrush(Qt.white))
        t.setPos(8, 4)
        f_sub = QFont(graph.font())
        f_sub.setPointSizeF(max(6.0, f_sub.pointSizeF() * 0.85))
        s = QGraphicsSimpleTextItem(_elide(info.get("description", ""), f_sub, NODE_W - 16), head)
        s.setFont(f_sub)
        s.setBrush(QBrush(QColor(255, 255, 255, 210)))
        s.setPos(8, 22)
        self.setToolTip(f"{self.title}\n{info.get('description', '')}")

        self.ports = []
        port_side = "src" if side == "in" else "dst"
        text = pal.text().color()
        for i, lab in enumerate(info["channels"]):
            y = HEADER_H + 4 + i * ROW_H + ROW_H / 2
            enabled = i < len(info["ports"])
            p = Port(self, port_side, i, lab, enabled)
            p.setPos(NODE_W if port_side == "src" else 0, y)
            self.ports.append(p)
            lt = QGraphicsSimpleTextItem(_elide(lab, graph.font(), NODE_W - 30), self)
            lt.setFont(graph.font())
            lt.setBrush(QBrush(text if enabled else QColor(150, 150, 150)))
            h = lt.boundingRect().height()
            lt.setPos(NODE_W - 14 - lt.boundingRect().width() if port_side == "src" else 14, y - h / 2)
        if not info["channels"]:
            lt = QGraphicsSimpleTextItem("no channels", self)
            lt.setBrush(QBrush(QColor(150, 150, 150)))
            lt.setPos(14, HEADER_H + 4)

    def itemChange(self, change, value):
        if change == GC.ItemPositionHasChanged:
            for p in self.ports:
                for w in p.wires:
                    w.update_path()
            self.graph.node_moved(self)
        return super().itemChange(change, value)

    def contextMenuEvent(self, e):
        self.graph.node_menu(self, e.screenPos())
        e.accept()


class Wire(QGraphicsPathItem):
    def __init__(self, graph, src, dst):
        super().__init__()
        self.graph, self.src, self.dst = graph, src, dst
        src.wires.append(self)
        dst.wires.append(self)
        self.setFlags(GI.ItemIsSelectable)
        self.setAcceptHoverEvents(True)
        self.setZValue(0)
        self.setToolTip(f"{src.node.title} · {src.label}  →  {dst.node.title} · {dst.label}\n"
                        "Double-click or press Delete to disconnect.")
        self._hot = False
        self.update_path()

    def detach(self):
        for p in (self.src, self.dst):
            if self in p.wires:
                p.wires.remove(self)

    @staticmethod
    def curve(a, b):
        path = QPainterPath(a)
        dx = max(60.0, abs(b.x() - a.x()) / 2)
        path.cubicTo(QPointF(a.x() + dx, a.y()), QPointF(b.x() - dx, b.y()), b)
        return path

    def update_path(self):
        self.setPath(self.curve(self.src.anchor(), self.dst.anchor()))
        self._style()

    def _style(self):
        hot = self._hot or self.isSelected()
        self.setPen(QPen(WIRE_HOT if hot else WIRE, 4 if hot else 2.5, Qt.SolidLine, Qt.RoundCap))

    def itemChange(self, change, value):
        if change == GC.ItemSelectedHasChanged:
            self._style()
        return super().itemChange(change, value)

    def shape(self):
        # a wider hit area than the drawn line, so wires are easy to click
        from PySide6.QtGui import QPainterPathStroker
        s = QPainterPathStroker()
        s.setWidth(12)
        return s.createStroke(self.path())

    def hoverEnterEvent(self, e):
        self._hot = True
        self._style()
        super().hoverEnterEvent(e)

    def hoverLeaveEvent(self, e):
        self._hot = False
        self._style()
        super().hoverLeaveEvent(e)

    def mouseDoubleClickEvent(self, e):
        self.graph.disconnect_wires([self])
        e.accept()

    def contextMenuEvent(self, e):
        m = QMenu()
        m.addAction("Disconnect", lambda: self.graph.disconnect_wires([self]))
        m.exec(e.screenPos())
        e.accept()


class RoutingGraph(QGraphicsView):
    """IS-08 routing as a node graph. Emits status(str) with short user-facing messages."""

    status = Signal(str)

    def __init__(self, studio):
        super().__init__()
        self.cm = studio.is08
        self.cfg = studio.cfg
        self.setScene(QGraphicsScene(self))
        self.setRenderHint(QPainter.Antialiasing)
        self.setDragMode(QGraphicsView.RubberBandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setViewportUpdateMode(QGraphicsView.BoundingRectViewportUpdate)
        self.nodes = {}            # io_id -> Node
        self.wires = {}            # (output_id, channel) -> Wire
        self._struct = None
        self._map = None
        self._drag = None          # (origin Port, temp QGraphicsPathItem)
        self._pan = None
        self._busy = False
        self._building = False     # placing nodes programmatically: don't treat it as a user move
        self._save_timer = QTimer(self, singleShot=True, interval=600, timeout=self._save_positions)
        self.timer = QTimer(self, interval=2000, timeout=lambda: self.refresh() if self.isVisible() else None)
        self.timer.start()
        self.refresh()

    # ------------------------------------------------------------ data
    def refresh(self, force=False):
        if self._busy and not force:
            return
        self._busy = True

        def fetch():
            return self.cm.inputs(), self.cm.outputs(), self.cm.active_map()

        def done(res):
            self._busy = False
            self._update(*res, force=force)

        def failed(msg):
            self._busy = False
            self.status.emit(f"Could not read routing: {msg}")
        run_async(fetch, on_done=done, on_error=failed)

    def _update(self, ins, outs, active, force=False):
        struct = (tuple((k, v["name"], v.get("description"), tuple(v["channels"]), len(v["ports"]))
                        for k, v in ins.items()),
                  tuple((k, v["name"], v.get("description"), tuple(v["channels"]), len(v["ports"]))
                        for k, v in outs.items()))
        if force or struct != self._struct:
            self._struct = struct
            self._build_nodes(ins, outs)
            self._map = None
        if self._map != active:
            self._map = active
            self._build_wires(active)
            routed = sum(1 for chans in active.values() for r in chans.values() if r.get("input"))
            self.status.emit(f"{len(ins)} inputs · {len(outs)} outputs · {routed} channels routed")

    def _build_nodes(self, ins, outs):
        sc = self.scene()
        for w in list(self.wires.values()):
            sc.removeItem(w)
        self.wires.clear()
        for n in self.nodes.values():
            sc.removeItem(n)
        self.nodes.clear()
        saved = self.cfg.data.get("graph_positions", {})
        self._building = True
        try:
            for col, (items, side) in enumerate(((ins, "in"), (outs, "out"))):
                y = 0.0
                for io_id, info in items.items():
                    n = Node(self, io_id, info, side)
                    pos = saved.get(io_id)
                    n.setPos(QPointF(*pos) if pos else QPointF(col * (NODE_W + COL_GAP), y))
                    sc.addItem(n)
                    self.nodes[io_id] = n
                    y += n.rect().height() + ROW_GAP
        finally:
            self._building = False
        self._fit_scene()

    def _build_wires(self, active):
        sc = self.scene()
        for w in list(self.wires.values()):
            w.detach()
            sc.removeItem(w)
        self.wires.clear()
        for oid, chans in active.items():
            onode = self.nodes.get(oid)
            if not onode:
                continue
            for ch, ref in chans.items():
                inode = self.nodes.get(ref.get("input"))
                idx, ch = ref.get("channel_index"), int(ch)
                if not inode or idx is None or ch >= len(onode.ports) or idx >= len(inode.ports):
                    continue
                w = Wire(self, inode.ports[idx], onode.ports[ch])
                sc.addItem(w)
                self.wires[(oid, ch)] = w

    def _fit_scene(self):
        r = self.scene().itemsBoundingRect().adjusted(-200, -150, 200, 150)
        self.scene().setSceneRect(r.united(QRectF(-100, -100, 2 * NODE_W + COL_GAP + 200, 400)))

    # ------------------------------------------------------------ apply
    def _apply(self, action, msg):
        self.status.emit("Applying…")

        def ok(_):
            self.status.emit(msg)
            self.refresh(force=False)

        def bad(m):
            self.status.emit(f"Failed: {m}")
            self.refresh(force=False)
        self._map = None  # make sure the next refresh redraws wires
        run_async(self.cm.apply_action, action, on_done=ok, on_error=bad)

    def connect_ports(self, a, b):
        src, dst = (a, b) if a.side == "src" else (b, a)
        oid, ch = dst.node.io_id, dst.index
        cur = (self._map or {}).get(oid, {}).get(str(ch), {})
        if cur.get("input") == src.node.io_id and cur.get("channel_index") == src.index:
            return
        # draw it straight away; the refresh after applying confirms or corrects it
        old = self.wires.pop((oid, ch), None)
        if old:
            old.detach()
            self.scene().removeItem(old)
        w = Wire(self, src, dst)
        self.scene().addItem(w)
        self.wires[(oid, ch)] = w
        self._apply({oid: {str(ch): {"input": src.node.io_id, "channel_index": src.index}}},
                    f"Routed {src.node.title} · {src.label} → {dst.node.title} · {dst.label}")

    def disconnect_wires(self, wires):
        action = {}
        for w in wires:
            action.setdefault(w.dst.node.io_id, {})[str(w.dst.index)] = {"input": None, "channel_index": None}
            w.detach()
            self.scene().removeItem(w)
            self.wires.pop((w.dst.node.io_id, w.dst.index), None)
        if action:
            n = len(wires)
            self._apply(action, f"Disconnected {n} channel{'s' if n != 1 else ''}")

    def connect_all(self, inode, onode):
        pairs = [(s, d) for s, d in zip(inode.ports, onode.ports) if s.enabled and d.enabled]
        if not pairs:
            self.status.emit("Nothing to connect: one of those streams isn't running yet.")
            return
        action = {onode.io_id: {str(d.index): {"input": inode.io_id, "channel_index": s.index} for s, d in pairs}}
        self._apply(action, f"Routed {len(pairs)} channel{'s' if len(pairs) != 1 else ''}: "
                            f"{inode.title} → {onode.title}")

    # ------------------------------------------------------------ menus
    def node_menu(self, node, screen_pos):
        m = QMenu()
        if node.side == "in":
            sub = m.addMenu("Connect all channels to")
            outs = [n for n in self.nodes.values() if n.side == "out"]
            for o in outs:
                sub.addAction(o.title, lambda o=o: self.connect_all(node, o))
            sub.setEnabled(bool(outs))
            mine = [w for p in node.ports for w in p.wires]
        else:
            ins = [n for n in self.nodes.values() if n.side == "in"]
            sub = m.addMenu("Take all channels from")
            for i in ins:
                sub.addAction(i.title, lambda i=i: self.connect_all(i, node))
            sub.setEnabled(bool(ins))
            mine = [w for p in node.ports for w in p.wires]
        act = m.addAction("Disconnect all", lambda: self.disconnect_wires(list(mine)))
        act.setEnabled(bool(mine))
        m.exec(screen_pos)

    def contextMenuEvent(self, e):
        if self.itemAt(e.pos()) is not None:
            return super().contextMenuEvent(e)
        m = QMenu(self)
        m.addAction("Fit to window", self.fit)
        m.addAction("Arrange in columns", self.reset_layout)
        m.exec(e.globalPos())

    def fit(self):
        r = self.scene().itemsBoundingRect().adjusted(-40, -40, 40, 40)
        if r.isValid():
            self.fitInView(r, Qt.KeepAspectRatio)
            if self.transform().m11() > 1.0:
                self.resetTransform()

    def reset_layout(self):
        with self.cfg.lock:
            self.cfg.data["graph_positions"] = {}
            self.cfg.save()
        self.refresh(force=True)

    # ------------------------------------------------------------ positions
    def node_moved(self, node):
        if self._drag is None and not self._building:
            self._save_timer.start()

    def _save_positions(self):
        with self.cfg.lock:
            pos = self.cfg.data.setdefault("graph_positions", {})
            for io_id, n in self.nodes.items():
                pos[io_id] = [round(n.pos().x()), round(n.pos().y())]
            self.cfg.save()
        self._fit_scene()

    # ------------------------------------------------------------ mouse / keys
    def _port_at(self, view_pos):
        for it in self.items(view_pos):
            if isinstance(it, Port):
                return it
        return None

    def mousePressEvent(self, e):
        if e.button() == Qt.MiddleButton:
            self._pan = e.position()
            self.setCursor(Qt.ClosedHandCursor)
            e.accept()
            return
        if e.button() == Qt.LeftButton:
            p = self._port_at(e.position().toPoint())
            if p is not None and p.enabled:
                temp = QGraphicsPathItem()
                temp.setPen(QPen(WIRE_HOT, 2.5, Qt.DashLine, Qt.RoundCap))
                temp.setZValue(3)
                self.scene().addItem(temp)
                self._drag = (p, temp)
                e.accept()
                return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._pan is not None:
            d = e.position() - self._pan
            self._pan = e.position()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - int(d.x()))
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - int(d.y()))
            e.accept()
            return
        if self._drag:
            origin, temp = self._drag
            a, b = origin.anchor(), self.mapToScene(e.position().toPoint())
            target = self._port_at(e.position().toPoint())
            if target is not None and origin.accepts(target):
                b = target.anchor()
            temp.setPath(Wire.curve(a, b) if origin.side == "src" else Wire.curve(b, a))
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._pan is not None and e.button() == Qt.MiddleButton:
            self._pan = None
            self.unsetCursor()
            e.accept()
            return
        if self._drag and e.button() == Qt.LeftButton:
            origin, temp = self._drag
            self._drag = None
            self.scene().removeItem(temp)
            target = self._port_at(e.position().toPoint())
            if target is not None and origin.accepts(target):
                self.connect_ports(origin, target)
            elif target is not None and target is not origin:
                self.status.emit("Connect an input channel (left) to an output channel (right).")
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            sel = [it for it in self.scene().selectedItems() if isinstance(it, Wire)]
            if sel:
                self.disconnect_wires(sel)
                e.accept()
                return
        super().keyPressEvent(e)

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            f = 1.15 if e.angleDelta().y() > 0 else 1 / 1.15
            s = self.transform().m11() * f
            if 0.3 <= s <= 2.5:
                self.scale(f, f)
            e.accept()
            return
        super().wheelEvent(e)

    def drawBackground(self, painter, rect):
        super().drawBackground(painter, rect)
        base = self.palette().window().color()
        dot = base.darker(118)
        painter.setPen(QPen(dot, 2))
        step = 24
        x0 = int(rect.left()) - int(rect.left()) % step
        y0 = int(rect.top()) - int(rect.top()) % step
        pts = [QPointF(x, y) for x in range(x0, int(rect.right()) + step, step)
               for y in range(y0, int(rect.bottom()) + step, step)]
        painter.drawPoints(pts)
