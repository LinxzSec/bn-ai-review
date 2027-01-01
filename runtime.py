"""UI-thread ownership, per-view sessions, and MCP adapter discovery."""
import ctypes
from threading import RLock
import binaryninja as bn
from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox
from PySide6.QtGui import QGuiApplication
from shiboken6 import isValid
from binaryninjaui import UIContext, UIContextNotification, FileContext
from .backend import Backend
from .core import ReviewQueue
from .core import ReviewError
from .native import NativeBackend
from .proxy import ReviewProxy
from .diagnostics import announce, VERSION
from .panes import view_frames


def deleted_qt_object(error):
    return (isinstance(error, RuntimeError) and "Internal C++ object" in str(error)
            and "already deleted" in str(error))


def view_key(view):
    return view.file.session_id, ctypes.addressof(view.handle.contents)


def on_main_thread(callback):
    if bn.is_main_thread():
        return callback()
    result, errors = [], []
    def invoke():
        try:
            result.append(callback())
        except BaseException as error:
            errors.append(error)
    bn.execute_on_main_thread_and_wait(invoke)
    if errors:
        raise errors[0]
    return result[0]


class Runtime:
    def __init__(self):
        self.sessions = {}
        self.closed_views = set()
        self.closed_files = set()
        self.proxy = None
        self._proxy_starting = self._proxy_stopping = False
        self.notification = None
        self.overlay = None
        self._sessions_lock = RLock()
        self._dirty_views = set()
        self._refresh_scheduled = False
        self._render_lock = RLock()
        self._render_stats = {}

    def queue(self, view):
        key = view_key(view)
        with self._sessions_lock:
            if key in self.closed_views or key[0] in self.closed_files:
                raise ReviewError("This binary view has closed or been replaced.")
            if key not in self.sessions:
                backend = Backend(view)
                self.sessions[key] = ReviewQueue(backend.transaction)
            return self.sessions[key]

    def existing_queue(self, view):
        if view is None:
            return None
        with self._sessions_lock:
            return self.sessions.get(view_key(view))

    def previews(self, view):
        # Render layers can run on workers. Never dispatch synchronously to the
        # UI thread from a render callback or create a backend while rendering.
        queue = self.existing_queue(view)
        return queue.previews() if queue else ()

    def record_render(self, surface, function=None, pending=0, placed=0, detail=""):
        """Bounded diagnostics, collected without logging from render workers."""
        info = {"function": function.start if function else None, "pending": pending,
                "placed": placed, "detail": detail}
        with self._render_lock:
            state = self._render_stats.setdefault(surface, {"calls": 0})
            state["calls"] += 1
            state["last"] = info
            if pending:
                state["last_pending"] = info
            if placed:
                state["last_placement"] = info

    def changed(self, view):
        """Coalesce UI refreshes after queue changes, including pure rejections."""
        self._dirty_views.add(view_key(view))
        if not self._refresh_scheduled:
            self._refresh_scheduled = True
            app = QApplication.instance()
            if app is not None:
                QTimer.singleShot(0, app, self._refresh_views)
            else:
                QTimer.singleShot(0, self._refresh_views)

    def _refresh_views(self):
        dirty, self._dirty_views = self._dirty_views, set()
        self._refresh_scheduled = False
        if not dirty:
            return
        def report(error):
            if not deleted_qt_object(error):
                bn.log_warn(f"AI Review: view discovery failed: {error}")
        for frame in view_frames(report):
            try:
                view = frame.getCurrentViewInterface()
                if view is None or not isValid(view):
                    continue
                data = view.getData()
                if data is not None and view_key(data) in dirty:
                    # Staging/rejection changes no database analysis state.
                    # Rebuild cached lines/graph contents to rerun render layers.
                    frame.refreshContents()
            except Exception as error:
                if not deleted_qt_object(error):
                    bn.log_warn(f"AI Review: view refresh failed: {error}")
        if self.overlay is not None:
            self.overlay.refresh()

    def decide(self, view, proposal_id, accept):
        def apply():
            queue = self.queue(view)
            result = queue.accept(proposal_id) if accept else queue.reject(proposal_id)
            self.changed(view)
            return result
        return on_main_thread(apply)

    def decide_inline(self, view, proposal_id, action):
        # A stale rendered token must not resurrect a closed or missing queue.
        queue = self.existing_queue(view)
        if not queue:
            return
        try:
            queue.get(proposal_id)
            return self.decide(view, proposal_id, action == "accept")
        except ReviewError:
            return

    def resolve(self, context):
        if not context:
            raise ReviewError("No MCP binary view selected.")
        matches = []
        for file in FileContext.getOpenFileContexts():
            if file.getMetadata().session_id == context["sessionId"]:
                matches.extend(v for v in file.getAllDataViews() if v.view_type == context["viewType"])
        if len(matches) != 1:
            raise ReviewError("MCP target is no longer an unambiguous open UI view.")
        return matches[0]

    def stage_native(self, context, name, args):
        def stage():
            view = self.resolve(context)
            queue = self.queue(view)
            edits = NativeBackend(view, args.get("arch")).request_native(name, args)
            result = queue.stage(edits, source="Built-in MCP · " + name)
            self.changed(view)
            return result
        return on_main_thread(stage)

    def locate_native_function(self, context, args):
        return on_main_thread(lambda: NativeBackend(self.resolve(context), args.get("arch")).locate_function(args["address"]))

    def close_view(self, view):
        key = view_key(view)
        with self._sessions_lock:
            self.closed_views.add(key)
            queue = self.sessions.pop(key, None)
        self._dirty_views.discard(key)
        if queue:
            queue.close()

    def close_file(self, session_id):
        with self._sessions_lock:
            self.closed_files.add(session_id)
            queues = [self.sessions.pop(key) for key in list(self.sessions) if key[0] == session_id]
        self._dirty_views = {key for key in self._dirty_views if key[0] != session_id}
        for queue in queues:
            queue.close()

    def list_native(self, context):
        if context is None:
            return []
        return on_main_thread(lambda: [p.summary() for p in self.queue(self.resolve(context)).items()])

    def can_start_proxy(self, *_):
        return self.proxy is None and not self._proxy_starting and not self._proxy_stopping

    def can_stop_proxy(self, *_):
        return self.proxy is not None and not self._proxy_starting and not self._proxy_stopping

    def can_copy_connection(self, *_):
        return self.can_stop_proxy()

    def start_proxy(self, *_):
        if not self.can_start_proxy():
            return
        self._proxy_starting = True
        try:
            settings = bn.Settings()
            port = settings.get_integer("ui.mcp.port")
            endpoint = settings.get_string("ui.mcp.endpoint") or "/mcp"
            url, ok = QInputDialog.getText(None, "AI Review MCP", "Built-in MCP URL (from MCP > Copy Connection Info):",
                                          text=f"http://127.0.0.1:{port or 24642}{endpoint}")
            if not ok:
                return
            proxy = ReviewProxy(self.stage_native, self.list_native, url,
                                settings.get_string("ui.mcp.token"), port=24643,
                                require_auth=False,
                                on_error=lambda message: announce(message, level="warning"),
                                locate_function=self.locate_native_function)
            proxy.start()
            self.proxy = proxy
            announce("Review proxy started at " + proxy.url + ". Localhost authentication disabled. Use Copy connection to configure agents.")
        except Exception as error:
            announce("Review proxy could not start: " + str(error), level="warning")
            QMessageBox.warning(None, "AI Review", str(error))
        finally:
            self._proxy_starting = False

    def stop_proxy(self, *_):
        if self.can_stop_proxy():
            proxy = self.proxy
            self._proxy_stopping = True
            # Shutdown may wait on network I/O; keep it off the GUI thread.
            import threading
            def stop():
                try:
                    proxy.stop()
                finally:
                    def finished():
                        self.proxy = None
                        self._proxy_stopping = False
                        announce("Review proxy stopped.")
                    on_main_thread(finished)
            threading.Thread(target=stop, daemon=True).start()

    def copy_connection(self, *_):
        if self.can_copy_connection():
            QGuiApplication.clipboard().setText(
                "url=" + self.proxy.url + "\nauthorization=disabled")

    def gate_label(self):
        if self._proxy_starting:
            return "Review proxy starting…"
        if self._proxy_stopping:
            return "Review proxy stopping…"
        if self.proxy:
            return "Review proxy: " + self.proxy.url + ". Localhost authentication disabled. Configure agents with Copy connection. Direct built-in connections bypass review."
        return "Review proxy stopped. Start it and configure agents with its connection info."

    def print_status(self, *_):
        announce(f"v{VERSION} enabled. Sidebar and inline decompiler review are ready. " + self.gate_label())
        if self.proxy:
            state = self.proxy.connection_status()
            announce(f"MCP: {state['successful_initializations']} successful client handshakes; {state['clients']} sessions. "
                     + ("Last connection error: " + state["last_error"] if state["last_error"] else "No connection error recorded."))
        with self._sessions_lock:
            queues = list(self.sessions.values())
        if self.overlay is not None:
            state = self.overlay.status()
            announce(f"Review buttons: {state['visible']} visible code-pane cards; {state['frames']} native panes; "
                     f"{state['cards']} attached cards; timer {'active' if state['timer_active'] else 'inactive'}.")
        else:
            announce("Review buttons: GUI manager has not initialized.")
        announce(f"Inline layer always enabled; {sum(len(queue.previews()) for queue in queues)} unresolved proposals across {len(queues)} views.")
        with self._render_lock:
            stats = {surface: dict(state) for surface, state in self._render_stats.items()}
        if not stats:
            announce("Inline renderer has not received any callbacks yet. Open a code or IL view to render proposals.")
        for surface, state in stats.items():
            info = state.get("last_placement", state.get("last_pending", state["last"]))
            location = f"function {info['function']:#x}; " if info["function"] is not None else ""
            announce(f"Inline {surface}: {state['calls']} callbacks; {location}{info['pending']} proposals seen, "
                     f"{info['placed']} annotations placed. {info['detail']}")

    def check_inline(self, view, address):
        from .diagnostics import probe_inline
        import json
        try:
            report = on_main_thread(lambda: probe_inline(view, address))
            announce("Inline core probe (separate from the visible pane): " + json.dumps(report))
        except Exception as error:
            announce("Inline core probe failed: " + str(error), level="warning")

    def start(self):
        app = QApplication.instance()
        if app is not None and QThread.currentThread() != app.thread():
            # UI plugins can be imported from a loader thread. Qt timers/widgets
            # must be created on QApplication's thread to receive events.
            QTimer.singleShot(0, app, self.start)
            return
        if self.notification is not None:
            return
        runtime = self
        class Notifications(UIContextNotification):
            def OnAfterCloseFile(self, context, file, frame):
                runtime.close_file(file.getMetadata().session_id)

            def OnDataViewReplaced(self, context, file, oldData, newData):
                runtime.close_view(oldData)

            def OnTokenDoubleClicked(self, context, frame, view, location, token):
                from .render import handle_double_click
                return handle_double_click(view, token)

        self.notification = Notifications()
        UIContext.registerNotification(self.notification)
        from .overlay import OverlayManager
        self.overlay = OverlayManager(self)


runtime = Runtime()
