"""Shared GUI helpers."""
from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal
from PySide6.QtWidgets import QMessageBox, QTableWidget, QTableWidgetItem, QAbstractItemView, QHeaderView


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(str)


class _Task(QRunnable):
    def __init__(self, fn, args):
        super().__init__()
        self.fn, self.args = fn, args
        self.signals = _Signals()

    def run(self):
        try:
            res = self.fn(*self.args)
        except Exception as e:  # noqa: BLE001
            self.signals.failed.emit(str(e))
        else:
            self.signals.done.emit(res)


_keep = set()


def run_async(fn, *args, on_done=None, on_error=None):
    """Run fn(*args) on a worker thread; callbacks run on the GUI thread."""
    t = _Task(fn, args)
    _keep.add(t.signals)

    def finish(cb, val):
        _keep.discard(t.signals)
        if cb:
            cb(val)
    t.signals.done.connect(lambda v: finish(on_done, v))
    t.signals.failed.connect(lambda m: finish(on_error, m))
    QThreadPool.globalInstance().start(t)


def make_table(headers, stretch_col=None, resizable=False):
    """A read-only, row-selecting table. resizable: columns are dragged to size by their header
    edges (the last one fills the rest); otherwise they size to their contents."""
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.SingleSelection)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.verticalHeader().setVisible(False)
    t.setAlternatingRowColors(True)
    h = t.horizontalHeader()
    if resizable:
        h.setSectionResizeMode(QHeaderView.Interactive)
        h.setStretchLastSection(True)
        h.setSectionsMovable(True)
        h.setMinimumSectionSize(40)
        return t
    h.setSectionResizeMode(QHeaderView.ResizeToContents)
    if stretch_col is not None:
        h.setSectionResizeMode(stretch_col, QHeaderView.Stretch)
    return t


def set_rows(table, rows, keys):
    """Fill a table with rows (lists of str); keys are stored per row (UserRole on col 0).
    Keeps the selection on the same key."""
    from PySide6.QtCore import Qt
    sel = selected_key(table)
    table.setRowCount(len(rows))
    for r, (row, key) in enumerate(zip(rows, keys)):
        for c, val in enumerate(row):
            item = table.item(r, c)
            if item is None:
                item = QTableWidgetItem()
                table.setItem(r, c, item)
            if item.text() != str(val):
                item.setText(str(val))
            if c == 0:
                item.setData(Qt.UserRole, key)
    if sel is not None:
        for r, key in enumerate(keys):
            if key == sel:
                table.selectRow(r)
                break


def selected_key(table):
    from PySide6.QtCore import Qt
    rows = table.selectionModel().selectedRows() if table.selectionModel() else []
    if not rows:
        return None
    item = table.item(rows[0].row(), 0)
    return item.data(Qt.UserRole) if item else None


def error(parent, text, title="ST2110 Studio"):
    QMessageBox.warning(parent, title, text)
