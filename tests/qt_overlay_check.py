"""Actual Qt mouse-click tests with native View ownership doubled.

Run separately: QT_QPA_PLATFORM=offscreen python3 tests/qt_overlay_check.py
Requires PySide6 (including an offscreen platform plugin). No database opens.
"""
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest

from PySide6.QtCore import Qt, QObject, QThread, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QAbstractScrollArea, QWidget
from shiboken6 import delete, isValid

import test_review
from test_review import FakeView
from bn_ai_review.core import ReviewQueue
from bn_ai_review.native import NativeBackend

ui = ModuleType("binaryninjaui")
ui.UIContext = SimpleNamespace(allContexts=lambda: [])
ui.ViewFrame = ui.UIContextNotification = ui.FileContext = object
sys.modules["binaryninjaui"] = ui
from bn_ai_review.overlay import ReviewCard, OverlayManager
from bn_ai_review.panes import native_id, UIContext

APP = QApplication.instance() or QApplication([])


class Pane(QAbstractScrollArea):
    def __init__(self, data):
        super().__init__()
        self.data, self.function, self.address, self.il = data, data.func, 0x1020, "Pseudo C"
        self.resize(800, 550)
        self.show()
    def widget(self): return self
    def getData(self): return self.data
    def getCurrentFunction(self): return self.function
    def getCurrentOffset(self): return self.address
    def getILViewType(self): return self.il


class Host:
    def __init__(self):
        self.queues, self.decisions = {}, []
    def existing_queue(self, data): return self.queues.get(id(data))
    def decide_inline(self, data, proposal_id, action):
        self.decisions.append((data, proposal_id, action))
        queue = self.existing_queue(data)
        return queue.accept(proposal_id) if action == "accept" else queue.reject(proposal_id)


class QtOverlayTests(unittest.TestCase):
    def setUp(self):
        self.data, self.host = FakeView(), Host()
        self.data.func.address_ranges = [SimpleNamespace(start=0x1000, end=0x1100)]
        self.queue = ReviewQueue(NativeBackend(self.data).transaction)
        self.host.queues[id(self.data)] = self.queue
        self.pane = Pane(self.data)
        APP.processEvents()
        self.card = ReviewCard(self.pane.viewport(), self.pane, self.host)
        self.card.refresh()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        if isValid(self.pane):
            delete(self.pane)
        APP.processEvents()

    def stage(self, address="0x1020", text="proposed"):
        proposal = self.queue.stage(NativeBackend(self.data).request_native("bn_comment_set", {"comment": address, "text": text}))
        self.card.refresh()
        APP.processEvents()
        return proposal

    def click(self, button):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        APP.processEvents()

    def wait_for_ready(self):
        for _ in range(100):
            if not self.card._cooldown:
                return
            QTest.qWait(10)
        self.fail("Review card cooldown did not end within one second")

    def test_card_is_hidden_without_proposals_and_creates_no_queue(self):
        self.assertFalse(self.card.isVisible())
        self.assertEqual(len(self.host.queues), 1)

    def test_actual_accept_mouse_click_applies_exactly_one_proposal(self):
        proposal = self.stage()
        self.assertTrue(self.card.isVisible())
        self.click(self.card.accept)
        self.assertEqual(proposal.status, "accepted")
        self.assertEqual(self.data.comments[0x1020], "proposed")
        self.assertEqual(self.data.writes, 1)
        self.assertFalse(self.card.isVisible())

    def test_actual_reject_mouse_click_performs_no_database_writes(self):
        proposal = self.stage()
        self.click(self.card.reject)
        self.assertEqual(proposal.status, "rejected")
        self.assertEqual(self.data.writes, 0)

    def test_selector_accepts_only_the_selected_proposal(self):
        first = self.stage()
        second = self.stage("0x1040", "second")
        self.card.selector.setCurrentIndex(1)
        self.click(self.card.accept)
        self.assertEqual((first.status, second.status), ("pending", "accepted"))
        self.assertEqual(self.data.comments, {0x1040: "second"})

    def test_conflict_disables_accept_and_leaves_reject_available(self):
        proposal = self.stage()
        self.data.comments[0x1020] = "manual"
        self.click(self.card.accept)
        self.wait_for_ready()
        self.assertEqual(proposal.status, "conflict")
        self.assertFalse(self.card.accept.isEnabled())
        self.assertTrue(self.card.reject.isEnabled())
        self.click(self.card.reject)
        self.assertEqual(proposal.status, "rejected")
        self.assertEqual(self.data.comments[0x1020], "manual")

    def test_navigation_between_press_and_release_cannot_retarget(self):
        proposal = self.stage()
        QTest.mousePress(self.card.accept, Qt.MouseButton.LeftButton)
        self.pane.function = SimpleNamespace(start=0x2000, arch=self.data.func.arch, address_ranges=[])
        QTest.mouseRelease(self.card.accept, Qt.MouseButton.LeftButton)
        self.assertEqual(proposal.status, "pending")
        self.assertEqual(self.data.writes, 0)

    def test_selection_change_between_press_and_release_keeps_original_proposal(self):
        first, second = self.stage(), self.stage("0x1040", "second")
        self.card.selector.setCurrentIndex(0)
        QTest.mousePress(self.card.accept, Qt.MouseButton.LeftButton)
        self.card.selector.setCurrentIndex(1)
        QTest.mouseRelease(self.card.accept, Qt.MouseButton.LeftButton)
        self.assertEqual((first.status, second.status), ("accepted", "pending"))

    def test_closed_queue_cancels_a_stale_button_click(self):
        proposal = self.stage()
        self.host.queues.clear()
        self.click(self.card.accept)
        self.assertEqual(proposal.status, "pending")
        self.assertEqual(self.data.writes, 0)
        self.assertFalse(self.card.isVisible())

    def test_all_il_surfaces_use_the_same_real_button_path(self):
        proposal = self.stage()
        for il in ("Pseudo C", "HLIL", "HLIL SSA", "MLIL", "MLIL SSA", "LLIL", "LLIL SSA", "Lifted IL", "Disassembly"):
            self.pane.il = il
            self.card.refresh()
            self.assertTrue(self.card.isVisible(), il)
            self.assertEqual(self.card.binding.proposal_id, proposal.id)
        self.click(self.card.reject)
        self.assertEqual(proposal.status, "rejected")

    def test_resize_keeps_card_inside_viewport(self):
        self.stage()
        self.pane.resize(310, 400)
        APP.processEvents()
        self.assertLessEqual(self.card.geometry().right(), self.pane.viewport().width())
        self.assertLessEqual(self.card.geometry().bottom(), self.pane.viewport().height())

    def test_hidden_tab_returns_with_a_valid_button_binding(self):
        proposal = self.stage()
        self.pane.hide()
        self.card.refresh()
        self.assertIsNone(self.card.binding)
        self.pane.show()
        self.card.refresh()
        APP.processEvents()
        self.click(self.card.reject)
        self.assertEqual(proposal.status, "rejected")

    def test_split_panes_share_decisions_and_deleted_panes_are_removed(self):
        self.stage()
        other = Pane(self.data)
        manager = OverlayManager(self.host)
        manager.timer.stop()
        views = [self.pane, other]
        manager.views = lambda: iter(views)
        manager.refresh()
        self.assertEqual(len(manager.cards), 2)
        self.click(manager.cards[native_id(other.viewport())].reject)
        manager.refresh()
        self.assertTrue(all(not card.isVisible() for card in manager.cards.values()))
        views.pop()
        delete(other)
        manager.refresh()
        self.assertEqual(len(manager.cards), 1)
        manager.deleteLater()

    def test_cooldown_prevents_double_click_from_accepting_next_proposal(self):
        first, second = self.stage(), self.stage("0x1040", "second")
        self.click(self.card.accept)
        self.click(self.card.accept)
        self.assertEqual((first.status, second.status), ("accepted", "pending"))

    def test_variable_rename_and_type_can_be_accepted_from_real_buttons(self):
        adapter = NativeBackend(self.data)
        rename = self.queue.stage(adapter.request_native("bn_variable_rename", {
            "function": "0x1000", "variable": "var_8", "newName": "packet"}))
        typ = self.queue.stage(adapter.request_native("bn_variable_set_type", {
            "function": "0x1000", "variable": "var_8", "definition": "char *"}))
        self.card.refresh()
        self.click(self.card.accept)
        self.wait_for_ready()
        self.click(self.card.accept)
        self.assertEqual((rename.status, typ.status), ("accepted", "accepted"))
        self.assertEqual((self.data.vars[0].name, str(self.data.vars[0].type)), ("packet", "char *"))

    def test_global_type_proposal_is_reviewable_in_a_code_pane(self):
        proposal = self.queue.stage(NativeBackend(self.data).request_native("bn_type_define", {"source": "struct Packet { int x; };"}))
        self.card.refresh()
        self.assertTrue(self.card.isVisible())
        self.click(self.card.accept)
        self.assertEqual(proposal.status, "accepted")
        self.assertIn("Packet", self.data.types)

    def test_native_tab_frames_are_discovered_without_window_child_search(self):
        self.stage()
        window, tab = QWidget(), QWidget()
        frame = SimpleNamespace(getCurrentViewInterface=lambda: self.pane)
        old_contexts = UIContext.allContexts
        UIContext.allContexts = lambda: [SimpleNamespace(mainWindow=lambda: window,
            getTabs=lambda: [tab], getAllViewFramesForTab=lambda t: [frame],
            getCurrentViewFrame=lambda: frame)]
        try:
            manager = OverlayManager(self.host)
            manager.timer.stop()
            self.assertEqual(len(manager.cards), 1)
            self.assertTrue(next(iter(manager.cards.values())).isVisible())
            manager.deleteLater()
        finally:
            UIContext.allContexts = old_contexts
            delete(window)
            delete(tab)

    def test_sidebar_connection_buttons_follow_state_even_without_queue_changes(self):
        import bn_ai_review.runtime as runtime_module
        for name in ("SidebarWidget", "SidebarWidgetType", "Sidebar", "SidebarWidgetLocation", "SidebarContextSensitivity", "UIActionHandler"):
            setattr(ui, name, QWidget if name == "SidebarWidget" else object)
        import bn_ai_review.ui as panel_module
        old_runtime = panel_module.runtime
        runtime = runtime_module.Runtime()
        panel_module.runtime = runtime
        panel = panel_module.ReviewPanel(None, None, self.pane.viewport())
        def states():
            return tuple(panel.connection_buttons[name].isEnabled() for name in ("Start proxy", "Stop proxy", "Copy connection"))
        try:
            self.assertEqual(states(), (True, False, False))
            runtime.proxy = SimpleNamespace(url="http://127.0.0.1:24643/mcp", require_auth=False)
            panel.refresh()
            self.assertEqual(states(), (False, True, True))
            runtime._proxy_stopping = True
            panel.refresh()
            self.assertEqual(states(), (False, False, False))
            runtime._proxy_stopping, runtime.proxy = False, None
            panel.refresh()
            self.assertEqual(states(), (True, False, False))
        finally:
            delete(panel)
            panel_module.runtime = old_runtime

    def test_loader_and_mcp_worker_dispatch_refresh_and_buttons_on_gui_thread(self):
        import ctypes
        import threading
        import bn_ai_review.runtime as runtime_module
        old_main = getattr(test_review.bn, "is_main_thread", None)
        old_dispatch = getattr(test_review.bn, "execute_on_main_thread_and_wait", None)
        old_contexts = UIContext.allContexts
        UIContext.registerNotification = lambda _: None
        class Dispatch(QObject):
            requested = Signal(object, object)
            def __init__(self):
                super().__init__()
                self.requested.connect(self.invoke, Qt.ConnectionType.QueuedConnection)
            def invoke(self, callback, done):
                try:
                    callback()
                finally:
                    done.set()
        dispatch = Dispatch()
        def on_main(callback):
            done = threading.Event()
            dispatch.requested.emit(callback, done)
            if not done.wait(2):
                raise RuntimeError("GUI dispatcher did not run")
        test_review.bn.is_main_thread = lambda: QThread.currentThread() == APP.thread()
        test_review.bn.execute_on_main_thread_and_wait = on_main
        self.data.session_id = 123
        self.data.handle = ctypes.pointer(ctypes.c_int(1))
        runtime = runtime_module.Runtime()
        runtime.resolve = lambda _: self.data
        snapshots = []
        frame = SimpleNamespace(getCurrentViewInterface=lambda: self.pane,
            refreshContents=lambda: snapshots.append((QThread.currentThread(), tuple(runtime.previews(self.data)))))
        UIContext.allContexts = lambda: [SimpleNamespace(getTabs=lambda: [self.pane],
            getAllViewFramesForTab=lambda _: [frame], getCurrentViewFrame=lambda: frame)]
        errors = []
        def run_worker(callback):
            def invoke():
                try:
                    callback()
                except BaseException as error:
                    errors.append(error)
            worker = threading.Thread(target=invoke)
            worker.start()
            for _ in range(300):
                APP.processEvents()
                if not worker.is_alive():
                    break
                QTest.qWait(5)
            worker.join(0.1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            APP.processEvents()
        try:
            run_worker(runtime.start)
            self.assertIsNotNone(runtime.overlay)
            self.assertEqual(runtime.overlay.thread(), APP.thread())
            self.assertTrue(runtime.overlay.timer.isActive())
            run_worker(lambda: runtime.stage_native({}, "bn_comment_set", {"comment": "0x1020", "text": "via MCP worker"}))
            self.assertEqual(self.data.writes, 0)
            self.assertEqual(len(snapshots[-1][1]), 1)
            self.assertEqual(snapshots[-1][0], APP.thread())
            card = next(iter(runtime.overlay.cards.values()))
            self.assertTrue(card.isVisible())
            self.click(card.accept)
            self.assertEqual(self.data.comments[0x1020], "via MCP worker")
            self.assertEqual(snapshots[-1][1], ())
        finally:
            UIContext.allContexts = old_contexts
            test_review.bn.is_main_thread = old_main
            test_review.bn.execute_on_main_thread_and_wait = old_dispatch
            if runtime.overlay is not None:
                runtime.overlay.timer.stop()
                delete(runtime.overlay)
            delete(dispatch)

    def test_manager_discovers_qt_frame_widgets_using_public_view_methods(self):
        self.stage()
        import bn_ai_review.overlay as overlay
        class Frame(QWidget):
            def getCurrentViewInterface(frame): return self.pane
        window = QWidget()
        frame = Frame(window)
        old_contexts = UIContext.allContexts
        UIContext.allContexts = lambda: [SimpleNamespace(getTabs=lambda: [window],
            getAllViewFramesForTab=lambda _: [frame], getCurrentViewFrame=lambda: frame)]
        try:
            manager = OverlayManager(self.host)
            manager.timer.stop()
            self.assertEqual(len(manager.cards), 1)
            self.assertTrue(manager.cards[native_id(self.pane.viewport())].isVisible())
            manager.deleteLater()
        finally:
            UIContext.allContexts = old_contexts
            delete(window)


if __name__ == "__main__":
    unittest.main()
