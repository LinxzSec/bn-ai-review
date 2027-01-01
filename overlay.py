"""Real Qt review buttons attached to each native code pane's viewport.

The public View API provides the owning widget and current function, but no
public Linear line-to-pixel mapping. A corner card keeps controls usable across
Linear/Graph, IL changes, scrolling, and zoom without guessing code-row pixels.
"""
from dataclasses import dataclass
from PySide6.QtCore import QObject, QEvent, QTimer, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QAbstractScrollArea, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout
from shiboken6 import isValid
from .core import ReviewError
from .diagnostics import announce
from .inline import compact, pane_proposals
from .panes import native_id, view_frames


@dataclass(frozen=True)
class ReviewBinding:
    data: object
    queue: object
    proposal_id: str
    function: tuple


def current_function(view):
    function = view.getCurrentFunction()
    return (function.start, function.arch.name) if function is not None else None


def viewport(view):
    widget = view.widget()
    return widget.viewport() if isinstance(widget, QAbstractScrollArea) else widget


class ReviewCard(QFrame):
    def __init__(self, parent, view, runtime):
        super().__init__(parent)
        self.view, self.runtime = view, runtime
        self.binding = None
        self.proposals = ()
        self._stamp = None
        self._pressed = {}
        self._cooldown = False
        self.setObjectName("bnAiReviewCard")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setAutoFillBackground(True)
        self.title = QLabel("AI Review", self)
        self.selector = QComboBox(self)
        self.selector.currentIndexChanged.connect(self.select)
        self.before = QLabel(self)
        self.after = QLabel(self)
        self.status = QLabel(self)
        for label in (self.title, self.before, self.after, self.status):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
        self.accept = QPushButton("Accept", self)
        self.reject = QPushButton("Reject", self)
        for action, button in (("accept", self.accept), ("reject", self.reject)):
            button.pressed.connect(lambda action=action: self._pressed.update({action: self.binding}))
            button.clicked.connect(lambda checked=False, action=action: self.decide(action))
        buttons = QHBoxLayout()
        buttons.addWidget(self.accept)
        buttons.addWidget(self.reject)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        for widget in (self.title, self.selector, self.before, self.after, self.status):
            layout.addWidget(widget)
        layout.addLayout(buttons)
        for key, button in (("Ctrl+Return", self.accept), ("Ctrl+Backspace", self.reject)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(button.click)
        parent.installEventFilter(self)
        self.hide()

    def refresh(self, view=None):
        if view is not None:
            self.view = view
        if not isValid(self.view) or not isValid(self.parentWidget()):
            return
        data = self.view.getData()
        queue = self.runtime.existing_queue(data)
        function = self.view.getCurrentFunction()
        if queue is None or function is None:
            self.binding = None
            self.hide()
            return
        ranges = tuple((r.start, r.end) for r in function.address_ranges)
        address = self.view.getCurrentOffset()
        signature = (function.start, function.arch.name)
        proposals = pane_proposals(queue.previews(), *signature, ranges, address)
        stamp = (id(queue), queue.revision, signature, tuple(p.id for p in proposals))
        if stamp != self._stamp or self.binding is None:
            selected = self.binding.proposal_id if self.binding else None
            self._stamp, self.proposals = stamp, proposals
            self.selector.blockSignals(True)
            self.selector.clear()
            for index, proposal in enumerate(proposals):
                self.selector.addItem(f"{index + 1}/{len(proposals)} · " + compact(proposal.edits[0].title, 65))
            index = next((i for i, p in enumerate(proposals) if p.id == selected), 0)
            if proposals:
                self.selector.setCurrentIndex(index)
            self.selector.blockSignals(False)
            self.select(index)
        if not proposals or not self.parentWidget().isVisible():
            self.binding = None
            self.hide()
            return
        self.position()
        self.show()
        self.raise_()

    def select(self, index):
        if not 0 <= index < len(self.proposals):
            self.binding = None
            self.accept.setEnabled(False)
            self.reject.setEnabled(False)
            return
        proposal = self.proposals[index]
        data = self.view.getData()
        self.binding = ReviewBinding(data, self.runtime.existing_queue(data), proposal.id, current_function(self.view))
        self.title.setText(f"AI Review · {proposal.id[:8]} · {proposal.status}")
        edit = proposal.edits[0]
        self.before.setText("− " + compact(edit.before or "<empty>"))
        self.after.setText("+ " + compact(edit.after or "<empty>"))
        self.before.setToolTip(edit.before)
        self.after.setToolTip(edit.after)
        message = proposal.error or (f"Reviews all {len(proposal.edits)} edits in this proposal." if len(proposal.edits) > 1 else "")
        self.status.setText(compact(message, 160))
        self.status.setVisible(bool(message))
        self.accept.setEnabled(proposal.status == "pending" and not self._cooldown)
        self.reject.setEnabled(proposal.status in ("pending", "conflict", "failed") and not self._cooldown)
        self.position()

    def decide(self, action):
        # Capture on press, not release: a timer/navigation event cannot retarget
        # an in-flight click to a different proposal, function, or BinaryView.
        binding = self._pressed.pop(action, None)
        if binding is None or self._cooldown or not isValid(self.view):
            return
        data = self.view.getData()
        if self.runtime.existing_queue(data) is not binding.queue or current_function(self.view) != binding.function:
            self.refresh()
            return
        self._cooldown = True
        self.accept.setEnabled(False)
        self.reject.setEnabled(False)
        try:
            self.runtime.decide_inline(binding.data, binding.proposal_id, action)
        except ReviewError as error:
            announce("Review button: " + str(error), level="warning")
        finally:
            self.refresh()
            QTimer.singleShot(250, self.end_cooldown)

    def end_cooldown(self):
        if not isValid(self):
            return
        self._cooldown = False
        self._stamp = None
        self.refresh()

    def position(self):
        parent = self.parentWidget()
        if parent is None or not isValid(parent):
            return
        self.setFixedWidth(max(160, min(420, parent.width() - 20)))
        self.layout().activate()
        self.adjustSize()
        self.move(max(0, parent.width() - self.width() - 10), max(0, parent.height() - self.height() - 10))

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.position()
        return False


class OverlayManager(QObject):
    def __init__(self, runtime):
        super().__init__()
        self.runtime, self.cards, self.errors = runtime, {}, set()
        self.frames_seen = 0
        self.timer = QTimer(self)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    def views(self):
        for frame in view_frames(self.report):
            self.frames_seen += 1
            try:
                view = frame.getCurrentViewInterface()
                if view is not None and isValid(view):
                    yield view
            except Exception as error:
                self.report(error)

    def refresh(self):
        seen = set()
        self.frames_seen = 0
        try:
            for view in self.views():
                parent = viewport(view)
                if parent is None or not isValid(parent):
                    continue
                key = native_id(parent)
                seen.add(key)
                card = self.cards.get(key)
                if card is None or not isValid(card):
                    card = self.cards[key] = ReviewCard(parent, view, self.runtime)
                try:
                    card.refresh(view)
                except Exception as error:
                    self.report(error)
        except Exception as error:
            self.report(error)
        for key in set(self.cards) - seen:
            card = self.cards.pop(key)
            if isValid(card):
                card.hide()
                card.deleteLater()

    def status(self):
        return {"frames": self.frames_seen, "cards": sum(isValid(card) for card in self.cards.values()),
                "visible": sum(isValid(card) and card.isVisible() for card in self.cards.values()),
                "timer_active": self.timer.isActive()}

    def report(self, error):
        message = str(error)
        if "already deleted" not in message and message not in self.errors:
            self.errors.add(message)
            announce("Review card: " + message, level="warning")
