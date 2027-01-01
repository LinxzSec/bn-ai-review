"""Native sidebar with a proposal list, textual diff, and local review actions."""
import difflib
import html
from PySide6.QtCore import Qt, QTimer, QRectF
from PySide6.QtGui import QImage, QPainter, QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTreeWidget,
    QTreeWidgetItem, QAbstractItemView, QTextBrowser, QSplitter, QCheckBox,
)
from binaryninjaui import (
    SidebarWidget, SidebarWidgetType, Sidebar, SidebarWidgetLocation,
    SidebarContextSensitivity, UIActionHandler,
)
from .runtime import runtime
from .core import ReviewError


def diff_html(proposal):
    output = []
    for edit in proposal.edits:
        output.append("<b>" + html.escape(edit.title) + "</b>")
        lines = list(difflib.unified_diff(edit.before.splitlines(), edit.after.splitlines(),
                                         fromfile="Current at proposal time", tofile="Proposed", lineterm=""))
        if not lines:
            lines = ["(No visible text change)"]
        colored = []
        for line in lines:
            color = "#df8585" if line.startswith("-") else "#83c99b" if line.startswith("+") else "#aaaaaa"
            colored.append(f'<span style="color:{color}">{html.escape(line)}</span>')
        output.append('<pre style="white-space:pre-wrap">' + "\n".join(colored) + "</pre>")
    return "<hr>".join(output)


class ReviewPanel(QWidget):
    def __init__(self, frame, data, parent=None):
        super().__init__(parent)
        self.frame, self.data = frame, data
        self._stamp = None
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.inline_hint = QLabel("In Pseudo C, HLIL, MLIL, and LLIL: use the AI Review card's Accept / Reject buttons.")
        self.inline_hint.setWordWrap(True)
        self.count = QLabel("No changes pending")
        connection = QHBoxLayout()
        self.connection_buttons = {}
        for label, callback in (("Start proxy", runtime.start_proxy),
                                ("Copy connection", runtime.copy_connection),
                                ("Stop proxy", runtime.stop_proxy)):
            button = QPushButton(label)
            button.clicked.connect(callback)
            self.connection_buttons[label] = button
            connection.addWidget(button)
        self.history = QCheckBox("Show resolved changes")
        self.history.toggled.connect(self.refresh)
        self.list = QTreeWidget()
        self.list.setHeaderLabels(["Proposed change", "Status"])
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setRootIsDecorated(False)
        self.list.itemSelectionChanged.connect(self.show_details)
        self.list.itemDoubleClicked.connect(lambda *_: self.navigate())
        self.details = QTextBrowser()
        self.details.setOpenExternalLinks(False)
        self.details.setPlaceholderText("Select a proposal to review its before/after diff.")
        self.meta = QLabel()
        self.meta.setWordWrap(True)
        self.meta.setTextFormat(Qt.TextFormat.PlainText)
        self.accept = QPushButton("Accept selected")
        self.reject = QPushButton("Reject selected")
        self.jump = QPushButton("Go to address")
        self.accept.clicked.connect(lambda: self.decide(True))
        self.reject.clicked.connect(lambda: self.decide(False))
        self.jump.clicked.connect(self.navigate)
        self.accept_all = QPushButton("Accept all pending")
        self.reject_all = QPushButton("Reject all pending")
        self.accept_all.clicked.connect(lambda: self.decide(True, all_pending=True))
        self.reject_all.clicked.connect(lambda: self.decide(False, all_pending=True))
        clear = QPushButton("Clear resolved")
        clear.clicked.connect(self.clear_history)
        controls = QHBoxLayout()
        for button in (self.accept, self.reject, self.jump):
            controls.addWidget(button)
        bulk = QHBoxLayout()
        for button in (self.accept_all, self.reject_all, clear):
            bulk.addWidget(button)
        header = QHBoxLayout()
        header.addWidget(self.count, 1)
        header.addWidget(self.history)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.list)
        splitter.addWidget(self.details)
        layout = QVBoxLayout(self)
        layout.addWidget(self.status)
        layout.addLayout(connection)
        layout.addWidget(self.inline_hint)
        layout.addLayout(header)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.meta)
        layout.addLayout(controls)
        layout.addLayout(bulk)
        # Shortcuts only act while focus is inside the review panel.
        for sequence, callback in (("Ctrl+Return", lambda: self.decide(True)),
                                   ("Ctrl+Backspace", lambda: self.decide(False))):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback)
        self.accept.setToolTip("Ctrl+Enter (Command+Enter on macOS)")
        self.reject.setToolTip("Ctrl+Backspace (Command+Backspace on macOS)")
        self.timer = QTimer(self)
        self.timer.setInterval(300)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def set_view(self, frame, data):
        self.frame, self.data = frame, data
        self._stamp = None
        self.refresh()

    def queue(self):
        try:
            return runtime.queue(self.data) if self.data is not None else None
        except ReviewError:
            return None

    def selected(self):
        queue = self.queue()
        return [queue.get(row.data(0, Qt.ItemDataRole.UserRole)) for row in self.list.selectedItems()] if queue else []

    def refresh(self, *_):
        self.status.setText(runtime.gate_label())
        for label, valid in (("Start proxy", runtime.can_start_proxy),
                             ("Stop proxy", runtime.can_stop_proxy),
                             ("Copy connection", runtime.can_copy_connection)):
            self.connection_buttons[label].setEnabled(valid())
        queue = self.queue()
        stamp = (id(queue), queue.revision if queue else 0, self.history.isChecked())
        if stamp == self._stamp:
            return
        self._stamp = stamp
        ids = {row.data(0, Qt.ItemDataRole.UserRole) for row in self.list.selectedItems()}
        items = queue.items() if queue else []
        pending = sum(p.status == "pending" for p in items)
        self.count.setText(f"{pending} pending proposal(s)")
        self.accept_all.setEnabled(pending > 0)
        self.reject_all.setEnabled(pending > 0)
        self.list.blockSignals(True)
        self.list.clear()
        for proposal in items:
            if not self.history.isChecked() and proposal.status != "pending":
                continue
            row = QTreeWidgetItem([proposal.title, proposal.status])
            row.setData(0, Qt.ItemDataRole.UserRole, proposal.id)
            self.list.addTopLevelItem(row)
            row.setSelected(proposal.id in ids)
        self.list.blockSignals(False)
        self.list.resizeColumnToContents(1)
        if not self.list.selectedItems() and self.list.topLevelItemCount():
            self.list.setCurrentItem(self.list.topLevelItem(0))
        self.show_details()

    def show_details(self):
        selected = self.selected()
        self.accept.setEnabled(bool(selected) and all(p.status == "pending" for p in selected))
        self.reject.setEnabled(bool(selected) and any(p.status in ("pending", "conflict", "failed") for p in selected))
        self.jump.setEnabled(bool(selected) and selected[0].edits[0].address is not None)
        if not selected:
            self.details.clear()
            self.meta.clear()
            return
        proposal = selected[0]
        self.details.setHtml(diff_html(proposal))
        self.meta.setText(f"{proposal.source} · {proposal.id[:10]} · {proposal.status}\n"
                          + (proposal.reason + "\n" if proposal.reason else "") + proposal.error)

    def decide(self, accept, all_pending=False):
        queue = self.queue()
        if not queue:
            return
        proposals = [p for p in queue.items() if p.status == "pending"] if all_pending else self.selected()
        for proposal in proposals:
            result = runtime.decide(self.data, proposal.id, accept)
            if result.status in ("failed", "conflict"):
                self.history.setChecked(True)
        self.refresh()

    def navigate(self):
        selected = self.selected()
        if selected and self.frame and selected[0].edits[0].address is not None:
            self.frame.getCurrentViewInterface().navigate(selected[0].edits[0].address)

    def clear_history(self):
        queue = self.queue()
        if queue:
            queue.clear_resolved()
            runtime.changed(self.data)
        self.refresh()


class ReviewSidebar(SidebarWidget):
    def __init__(self, frame, data):
        super().__init__("AI Review")
        self.actionHandler = UIActionHandler()
        self.actionHandler.setupActionHandler(self)
        self.panel = ReviewPanel(frame, data, self)
        QVBoxLayout(self).addWidget(self.panel)

    def notifyViewChanged(self, frame):
        data = frame.getCurrentViewInterface().getData() if frame is not None else None
        self.panel.set_view(frame, data)


class ReviewSidebarType(SidebarWidgetType):
    def __init__(self):
        icon = QImage(56, 56, QImage.Format.Format_RGB32)
        icon.fill(0)
        painter = QPainter(icon)
        painter.setFont(QFont("Sans Serif", 32))
        painter.setPen(QColor("white"))
        painter.drawText(QRectF(0, 0, 56, 56), Qt.AlignmentFlag.AlignCenter, "±")
        painter.end()
        super().__init__(icon, "AI Review")

    def createWidget(self, frame, data):
        return ReviewSidebar(frame, data)

    def defaultLocation(self):
        return SidebarWidgetLocation.RightContent

    def contextSensitivity(self):
        return SidebarContextSensitivity.SelfManagedSidebarContext


def register():
    Sidebar.addSidebarWidgetType(ReviewSidebarType())
