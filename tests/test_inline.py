"""Inline placement, token isolation, shared decisions, and view refresh tests."""
import ctypes
from dataclasses import FrozenInstanceError
import importlib.util
from tempfile import TemporaryDirectory
from pathlib import Path
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from test_review import FakeView, bn
from bn_ai_review.core import Edit, ReviewQueue, ProposalPreview, EditPreview
from bn_ai_review.inline import (
    ACTION_MARKER, LineAnchor, placements, preview_rows, action_identity, pane_proposals,
)
from bn_ai_review.native import NativeBackend
from bn_ai_review.diagnostics import VERSION

ROOT = Path(__file__).resolve().parents[1]


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def proposal(kind="variable_name", target=("variable", 0x1000, "x86_64", 9), address=0x1000):
    return ProposalPreview("a" * 32, (EditPreview(kind, target, "Variable name", "var_8", "length", address),), "pending", "")


def token(typ=9, text="[Accept]", value=int("a" * 16, 16), names=None, context=0):
    return SimpleNamespace(type=typ, text=text, value=value, context=context,
                           typeNames=[ACTION_MARKER, "a" * 32] if names is None else names)


class PlacementTests(unittest.TestCase):
    def test_pane_controls_match_functions_ranges_and_global_types_across_il(self):
        variable = proposal()
        comment = proposal("comment", ("comment", 0x1020), 0x1020)
        gap = proposal("comment", ("comment", 0x1080), 0x1080)
        global_type = proposal("define_type", ("type", "Packet"), None)
        other_function = proposal("variable_name", ("variable", 0x2000, "x86_64", 9), 0x2000)
        result = pane_proposals([variable, comment, gap, global_type, other_function], 0x1000, "x86_64",
                               [(0x1000, 0x1040), (0x1090, 0x1100)], 0x1000)
        self.assertEqual(result, (variable, comment, global_type))

    def test_linear_il_entry_previews_do_not_repeat_in_other_blocks(self):
        variable = proposal()
        comment = proposal("comment", ("comment", 0x1000), 0x1000)
        first = placements([variable, comment], [LineAnchor(0x1000)], 0x1000, "x86_64", entry_only=True)
        second = placements([variable, comment], [LineAnchor(0x1020, (9,))], 0x1000, "x86_64", entry_only=True)
        self.assertEqual(first[0], [variable, comment])
        self.assertEqual(second, {})

    def test_variable_identity_and_first_use(self):
        anchors = [LineAnchor(0x1000), LineAnchor(0x1020, (9,)), LineAnchor(0x1030, (9,))]
        result = placements([proposal()], anchors, 0x1000, "x86_64")
        self.assertEqual(list(result), [1])

    def test_missing_variable_falls_back_to_function(self):
        self.assertEqual(list(placements([proposal()], [LineAnchor(0x1010)], 0x1000, "x86_64")), [0])

    def test_other_function_or_architecture_is_excluded(self):
        for start, arch in ((0x2000, "x86_64"), (0x1000, "aarch64")):
            self.assertEqual(placements([proposal()], [LineAnchor(0x1000, (9,))], start, arch), {})

    def test_comment_exact_address_and_unrepresented_targets(self):
        p = proposal("comment", ("comment", 0x1020), 0x1020)
        self.assertEqual(list(placements([p], [LineAnchor(0x1000), LineAnchor(0x1020)], 0x1000, "x86_64")), [1])
        self.assertEqual(placements([p], [LineAnchor(0x1000)], 0x1000, "x86_64"), {})
        typ = proposal("define_type", ("type", "Packet"), None)
        self.assertEqual(placements([typ], [LineAnchor(0x1000)], 0x1000, "x86_64"), {})

    def test_function_signature_uses_function_anchor(self):
        p = proposal("function_type", ("function_type", 0x1000, "x86_64"))
        self.assertEqual(list(placements([p], [LineAnchor(0x1020)], 0x1000, "x86_64")), [0])

    def test_atomic_batch_has_one_annotation(self):
        p = proposal()
        p = ProposalPreview(p.id, p.edits + (EditPreview("comment", ("comment", 0x1030), "Comment", "", "x", 0x1030),), p.status, "")
        result = placements([p], [LineAnchor(0x1000), LineAnchor(0x1020, (9,)), LineAnchor(0x1030)], 0x1000, "x86_64")
        self.assertEqual(sum(map(len, result.values())), 1)
        self.assertIn("all 2 edits", " ".join(text for _, text in preview_rows(p)))

    def test_preview_is_bounded_and_controls_cannot_be_injected(self):
        p = proposal()
        e = EditPreview("comment", ("comment", 0x1000), "a\n\x1b\u202e" * 100, "x" * 5000, "[Accept]\n[Reject]", 0x1000)
        p = ProposalPreview(p.id, (e,) * 20, "pending", "")
        rows = preview_rows(p)
        self.assertLess(len(rows), 15)
        self.assertTrue(all(len(text) < 180 for _, text in rows))
        self.assertFalse(any("\n" in text or "\x1b" in text or "\u202e" in text for _, text in rows))
        self.assertFalse(any(role == "actions" for role, _ in rows))

    def test_action_requires_tag_type_id_value_and_exact_label(self):
        self.assertEqual(action_identity(token(), 9), ("a" * 32, "accept"))
        self.assertEqual(action_identity(token(text="[Reject]"), 9), ("a" * 32, "reject"))
        for t in (token(typ=29), token(names=[]), token(value=0), token(text="[Accept] extra"),
                  token(names=[ACTION_MARKER, "not an ID"]), token(names=["other", "a" * 32])):
            self.assertIsNone(action_identity(t, 9))

    def test_snapshot_is_immutable_read_only_and_tracks_resolution(self):
        view = FakeView()
        backend = NativeBackend(view)
        queue = ReviewQueue(backend.transaction)
        p = queue.stage(backend.request_native("bn_comment_set", {"comment": "0x1000", "text": "new"}))
        snapshot = queue.previews()
        self.assertEqual(view.writes, 0)
        with self.assertRaises(FrozenInstanceError):
            snapshot[0].edits[0].after = "changed"
        queue.reject(p.id)
        self.assertEqual(queue.previews(), ())
        self.assertEqual(snapshot[0].status, "pending")
        self.assertEqual(view.writes, 0)


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.pending = [proposal()]
        self.decisions = []
        rt = ModuleType("bn_ai_review.runtime")
        rt.runtime = SimpleNamespace(previews=lambda _: tuple(self.pending),
            decide_inline=lambda *args: self.decisions.append(args), record_render=lambda *args, **kwargs: None)
        api = ModuleType("binaryninja")
        api.RenderLayer = type("RenderLayer", (), {"apply_to_linear_view_object": lambda _, obj, prev, next, lines: lines})
        api.RenderLayerDefaultEnableState = SimpleNamespace(EnabledByDefaultRenderLayerDefaultEnableState=1,
            AlwaysEnabledRenderLayerDefaultEnableState=2)
        api.InstructionTextTokenType = SimpleNamespace(LocalVariableToken=66, AnnotationToken=9, CommentToken=29, TextToken=0)
        api.InstructionTextTokenContext = SimpleNamespace(LocalVariableTokenContext=1)
        api.LinearDisassemblyLineType = SimpleNamespace(NoteLineType=13, CodeDisassemblyLineType=1)
        api.InstructionTextToken = lambda typ, text, **kwargs: SimpleNamespace(type=typ, text=text, context=0, typeNames=[], **kwargs) if "typeNames" not in kwargs else SimpleNamespace(type=typ, text=text, context=0, **kwargs)
        api.HighlightStandardColor = SimpleNamespace(BlueHighlightColor=1, RedHighlightColor=2, GreenHighlightColor=3, YellowHighlightColor=4)
        api.DisassemblyTextLine = lambda tokens, address, color=None: SimpleNamespace(tokens=tokens, address=address, color=color, il_instruction=None)
        api.LinearDisassemblyLine = lambda typ, func, block, contents, view: SimpleNamespace(type=typ, function=func, block=block, contents=contents, view=view)
        with patch.dict("sys.modules", {"binaryninja": api, "bn_ai_review.runtime": rt}):
            self.render = load_module("bn_ai_review.render_test", "render.py")
        self.data = object()
        self.function = SimpleNamespace(start=0x1000, arch=SimpleNamespace(name="x86_64"), view=self.data)

    def line(self, address, variable=False):
        return SimpleNamespace(address=address, tokens=[token(typ=66 if variable else 0, text="var_8" if variable else "code", value=9, names=[])])

    def test_linear_inserts_once_preserves_code_and_uses_same_queue(self):
        code = [self.line(0x1000), self.line(0x1020, True), self.line(0x1030, True)]
        lines = [SimpleNamespace(contents=line, function=self.function, block=None, view=self.data) for line in code]
        rendered = self.render.ReviewRenderLayer().apply_to_high_level_il_body(self.function, lines)
        self.assertEqual([row.contents for row in rendered if row in lines], code)
        actions = [t for row in rendered for t in row.contents.tokens if t.type == 9]
        self.assertEqual(actions, [])
        self.assertEqual(sum(t.text.startswith("    // AI review ") for row in rendered for t in row.contents.tokens), 1)
        self.assertTrue(all(row.type == 1 for row in rendered if row not in lines))
        self.assertIs(rendered[0], lines[0])
        # Old action tokens are still consumed safely, but new previews contain no controls.
        self.assertTrue(self.render.handle_double_click(SimpleNamespace(getData=lambda: self.data), SimpleNamespace(token=token())))
        self.assertEqual(self.decisions, [(self.data, "a" * 32, "accept")])
        self.pending.clear()
        self.assertIs(self.render.ReviewRenderLayer().apply_to_high_level_il_body(self.function, lines), lines)

    def test_graph_deduplicates_across_blocks_including_other_il(self):
        nodes = [SimpleNamespace(basic_block=SimpleNamespace(is_high_level_il=True), lines=[self.line(0x1010, True)]),
                 SimpleNamespace(basic_block=SimpleNamespace(is_high_level_il=True), lines=[self.line(0x1020, True)]),
                 SimpleNamespace(basic_block=SimpleNamespace(is_high_level_il=False), lines=[self.line(0x1030, True)])]
        graph = SimpleNamespace(function=self.function, is_high_level_il=False, nodes=nodes)
        self.render.ReviewRenderLayer().apply_to_flow_graph(graph)
        self.assertEqual(sum(t.text.startswith("    // AI review ") for n in nodes for line in n.lines for t in line.tokens), 1)
        self.assertEqual(len(nodes[1].lines), 1)
        self.assertEqual(len(nodes[2].lines), 1)

    def test_layer_is_always_active_for_existing_view_settings(self):
        self.assertEqual(self.render.ReviewRenderLayer.default_enable_state, 2)

    def test_mlil_graph_gets_review_previews(self):
        node = SimpleNamespace(basic_block=SimpleNamespace(is_high_level_il=False), lines=[self.line(0x1000, True)])
        graph = SimpleNamespace(function=self.function, is_high_level_il=False, nodes=[node])
        self.render.ReviewRenderLayer().apply_to_flow_graph(graph)
        self.assertTrue(any(self.render.is_review_line(line) for line in node.lines))

    def test_llil_linear_entry_gets_review_previews(self):
        lines = [SimpleNamespace(type=1, contents=self.line(0x1000), function=self.function, block=None, view=self.data)]
        obj = SimpleNamespace(identifier=SimpleNamespace(name="LLIL Basic Block"))
        rendered = self.render.ReviewRenderLayer().apply_to_linear_view_object(obj, None, None, lines)
        self.assertTrue(any(self.render.is_review_line(line.contents) for line in rendered))

    def test_linear_native_body_dispatch_handles_leading_line_without_function(self):
        line = self.line(0x1010, True)
        lines = [SimpleNamespace(contents=self.line(0), function=None, block=None, view=self.data),
                 SimpleNamespace(contents=line, function=self.function, block=None, view=self.data)]
        obj = SimpleNamespace(identifier=SimpleNamespace(name="Language Representation Function Body"))
        rendered = self.render.ReviewRenderLayer().apply_to_linear_view_object(obj, None, None, lines)
        self.assertEqual(sum(t.text.startswith("    // AI review ") for row in rendered for t in row.contents.tokens), 1)
        self.assertTrue(all(row.function is self.function for row in rendered if row not in lines))

    def test_pseudo_c_graph_includes_nodes_without_basic_blocks(self):
        node = SimpleNamespace(basic_block=None, lines=[self.line(0x1010, True)])
        graph = SimpleNamespace(function=self.function, is_high_level_il=True, nodes=[node])
        self.render.ReviewRenderLayer().apply_to_flow_graph(graph)
        self.assertEqual(sum(t.text.startswith("    // AI review ") for row in node.lines for t in row.tokens), 1)

    def test_repeated_render_does_not_duplicate_and_clears_resolved_rows(self):
        line = self.line(0x1010, True)
        node = SimpleNamespace(basic_block=SimpleNamespace(is_high_level_il=True), lines=[line])
        graph = SimpleNamespace(function=self.function, is_high_level_il=True, nodes=[node])
        layer = self.render.ReviewRenderLayer()
        layer.apply_to_flow_graph(graph)
        count = len(node.lines)
        layer.apply_to_flow_graph(graph)
        self.assertEqual(len(node.lines), count)
        self.pending.clear()
        layer.apply_to_flow_graph(graph)
        self.assertEqual(node.lines, [line])

        self.pending.append(proposal())
        original = [SimpleNamespace(contents=line, function=self.function, block=None, view=self.data)]
        rendered = layer.apply_to_high_level_il_body(self.function, original)
        self.assertEqual(len(layer.apply_to_high_level_il_body(self.function, rendered)), len(rendered))
        self.pending.clear()
        self.assertEqual(layer.apply_to_high_level_il_body(self.function, rendered), original)

    def test_conflict_preview_shows_error_and_has_no_text_controls(self):
        p = proposal()
        p = ProposalPreview(p.id, p.edits, "conflict", "Database changed")
        lines = self.render.annotation_lines(p, self.line(0x1000))
        self.assertEqual([t.text for line in lines for t in line.tokens if t.type == 9], [])
        self.assertTrue(any("Database changed" in t.text for line in lines for t in line.tokens))
        self.assertTrue(all(line.il_instruction is None for line in lines))

    def test_ordinary_token_double_click_passes_through(self):
        self.assertFalse(self.render.handle_double_click(SimpleNamespace(getData=lambda: self.data), SimpleNamespace(token=token(typ=29, names=[]))))
        self.assertEqual(self.decisions, [])


class RuntimeTests(unittest.TestCase):
    def test_plugin_runtime_activates_code_pane_button_manager(self):
        import sys
        overlay = ModuleType("bn_ai_review.overlay")
        managers = []
        overlay.OverlayManager = lambda runtime: managers.append(runtime) or SimpleNamespace(cards={})
        self.module.UIContext.registerNotification = lambda _: None
        with patch.dict(sys.modules, {"bn_ai_review.overlay": overlay}):
            self.runtime.start()
        self.assertEqual(managers, [self.runtime])
        self.assertIsNotNone(self.runtime.overlay)

    def test_command_menu_uses_lifecycle_validators_and_omits_auth_options(self):
        import sys
        registered = []
        api = ModuleType("binaryninja")
        api.core_ui_enabled = lambda: True
        api.PluginCommand = SimpleNamespace(
            register_global=lambda *args: registered.append(args),
            register=lambda *args: None, register_for_address=lambda *args: None)
        rt, ui, render, diagnostics = (ModuleType("bn_ai_review." + name) for name in ("runtime", "ui", "render", "diagnostics"))
        rt.runtime = self.runtime
        self.runtime.start = lambda: None
        ui.register = render.register = diagnostics.startup = lambda: None
        with patch.dict(sys.modules, {"binaryninja": api, "bn_ai_review.runtime": rt,
                "bn_ai_review.ui": ui, "bn_ai_review.render": render, "bn_ai_review.diagnostics": diagnostics}):
            exec(compile((ROOT / "__init__.py").read_text(), str(ROOT / "__init__.py"), "exec"),
                 {"__name__": "bn_ai_review.entrypoint_check", "__package__": "bn_ai_review"})
        commands = {name.split("\\")[-1]: valid for name, _, action, valid in registered}
        self.assertEqual(set(commands), {"Start Review Proxy", "Stop Review Proxy", "Copy Review Connection Info"})
        self.assertTrue(commands["Start Review Proxy"]())
        self.assertFalse(commands["Stop Review Proxy"]())
        self.runtime.proxy = object()
        self.assertFalse(commands["Start Review Proxy"]())
        self.assertTrue(commands["Stop Review Proxy"]())
        self.assertTrue(commands["Copy Review Connection Info"]())
        self.runtime._proxy_stopping = True
        self.assertTrue(all(not valid() for valid in commands.values()))

    def test_start_stop_and_copy_are_disabled_during_transitions(self):
        self.assertTrue(self.runtime.can_start_proxy())
        self.assertFalse(self.runtime.can_stop_proxy())
        self.assertFalse(self.runtime.can_copy_connection())
        self.runtime._proxy_starting = True
        self.assertFalse(self.runtime.can_start_proxy())
        self.runtime._proxy_starting = False
        self.runtime.proxy = object()
        self.assertFalse(self.runtime.can_start_proxy())
        self.assertTrue(self.runtime.can_stop_proxy())
        self.runtime._proxy_stopping = True
        self.assertFalse(self.runtime.can_start_proxy())
        self.assertFalse(self.runtime.can_stop_proxy())
        self.assertFalse(self.runtime.can_copy_connection())

    def test_proxy_cancellation_restores_start_availability(self):
        self.module.bn.Settings = lambda: SimpleNamespace(get_integer=lambda _: 24642, get_string=lambda _: "/mcp")
        self.module.QInputDialog = SimpleNamespace(getText=lambda *args, **kwargs: ("", False))
        self.runtime.start_proxy()
        self.assertTrue(self.runtime.can_start_proxy())
        self.assertFalse(self.runtime.can_stop_proxy())

    def test_proxy_shutdown_prevents_restart_until_listener_is_closed(self):
        import threading
        entered, release = threading.Event(), threading.Event()
        def stop():
            entered.set()
            release.wait(2)
        self.runtime.proxy = SimpleNamespace(stop=stop)
        self.module.announce = lambda *_: None
        self.runtime.stop_proxy()
        self.assertTrue(entered.wait(1))
        self.assertFalse(self.runtime.can_start_proxy())
        self.assertFalse(self.runtime.can_stop_proxy())
        self.assertIn("stopping", self.runtime.gate_label())
        release.set()
        for _ in range(100):
            if self.runtime.can_start_proxy():
                break
            release.wait(0.01)
            threading.Event().wait(0.001)
        self.assertTrue(self.runtime.can_start_proxy())

    def test_proxy_restart_uses_no_auth_and_does_not_read_legacy_settings(self):
        import secrets
        class Settings:
            def get_integer(self, key): return 24642
            def get_string(self, key): return "/mcp" if key == "ui.mcp.endpoint" else ""
        class Proxy:
            def __init__(self, *args, token=None, require_auth=True, **kwargs):
                self.token = token or secrets.token_urlsafe(32)
                self.require_auth, self.url = require_auth, "http://127.0.0.1:24643/mcp"
            def start(self): pass
        with TemporaryDirectory() as directory:
            path = Path(directory) / "bn_ai_review" / "connection.json"
            path.parent.mkdir()
            self.module.bn.Settings = Settings
            self.module.bn.user_directory = lambda: directory
            self.module.QInputDialog = SimpleNamespace(getText=lambda *args, **kwargs: ("http://127.0.0.1:24642/mcp", True))
            self.module.ReviewProxy = Proxy
            self.module.announce = lambda *args, **kwargs: None
            for legacy in ('{"token":"' + 'a' * 43 + '","require_auth":true}', '{malformed'):
                path.write_text(legacy)
                restarted = self.module.Runtime()
                restarted.start_proxy()
                self.assertFalse(restarted.proxy.require_auth)
                self.assertEqual(path.read_text(), legacy)

    def test_copy_disabled_connection_omits_bearer_token(self):
        copied = []
        self.module.QGuiApplication = SimpleNamespace(clipboard=lambda: SimpleNamespace(setText=copied.append))
        self.runtime.proxy = SimpleNamespace(url="http://127.0.0.1:24643/mcp", token="must-not-copy", require_auth=False)
        self.runtime.copy_connection()
        self.assertEqual(copied, ["url=http://127.0.0.1:24643/mcp\nauthorization=disabled"])

    def setUp(self):
        self.callbacks = []
        self.frames = []
        ui = ModuleType("binaryninjaui")
        ui.UIContextNotification = object
        ui.FileContext = object
        ui.ViewFrame = object
        ui.UIContext = SimpleNamespace(allContexts=lambda: [SimpleNamespace(
            getTabs=lambda: [object()], getAllViewFramesForTab=lambda _: self.frames,
            getCurrentViewFrame=lambda: self.frames[0] if self.frames else None)])
        qtcore = ModuleType("PySide6.QtCore")
        qtcore.QTimer = SimpleNamespace(singleShot=lambda *args: self.callbacks.append(args[-1]))
        qtcore.QThread = SimpleNamespace(currentThread=lambda: None)
        qtwidgets = ModuleType("PySide6.QtWidgets")
        qtwidgets.QInputDialog = qtwidgets.QMessageBox = object
        qtwidgets.QApplication = SimpleNamespace(instance=lambda: None)
        qtgui = ModuleType("PySide6.QtGui")
        qtgui.QGuiApplication = object
        shiboken = ModuleType("shiboken6")
        shiboken.isValid = lambda obj: getattr(obj, "_qt_valid", True)
        shiboken.getCppPointer = lambda obj: (id(obj),)
        with patch.dict("sys.modules", {"binaryninjaui": ui, "PySide6.QtCore": qtcore,
                "PySide6.QtWidgets": qtwidgets, "PySide6.QtGui": qtgui, "shiboken6": shiboken}):
            self.panes = load_module("bn_ai_review.panes_test", "panes.py")
            with patch.dict("sys.modules", {"bn_ai_review.panes": self.panes}):
                self.module = load_module("bn_ai_review.runtime_test", "runtime.py")
        self.module.bn = SimpleNamespace(is_main_thread=lambda: True, log_warn=lambda *_: None)
        self.runtime = self.module.Runtime()
        self.view = FakeView()
        self.view.session_id = 7
        self.handle_value = ctypes.c_int(42)
        self.view.handle = ctypes.pointer(self.handle_value)
        self.queue = self.runtime.queue(self.view)

    def stage(self):
        return self.queue.stage(NativeBackend(self.view).request_native("bn_comment_set", {"comment": "0x1000", "text": "new"}))

    def test_inline_then_sidebar_decision_is_idempotent(self):
        p = self.stage()
        self.assertEqual(self.runtime.previews(self.view)[0].id, p.id)
        self.runtime.decide_inline(self.view, p.id, "accept")
        self.runtime.decide(self.view, p.id, True)
        self.assertEqual(self.view.writes, 1)
        self.assertEqual(self.runtime.previews(self.view), ())

    def test_sidebar_reject_then_stale_inline_accept_has_no_writes(self):
        p = self.stage()
        self.runtime.decide(self.view, p.id, False)
        self.runtime.decide_inline(self.view, p.id, "accept")
        self.assertEqual(p.status, "rejected")
        self.assertEqual(self.view.writes, 0)

    def test_closed_and_unknown_tokens_cannot_create_queue_or_apply(self):
        p = self.stage()
        self.runtime.decide_inline(self.view, "missing", "accept")
        self.runtime.close_view(self.view)
        self.runtime.decide_inline(self.view, p.id, "accept")
        self.assertEqual(self.runtime.previews(self.view), ())
        self.assertEqual(self.runtime.sessions, {})
        self.assertEqual(self.view.writes, 0)

    def test_conflict_from_inline_retains_rejection_and_prevents_overwrite(self):
        p = self.stage()
        self.view.comments[0x1000] = "manual"
        self.runtime.decide_inline(self.view, p.id, "accept")
        self.assertEqual(self.runtime.previews(self.view)[0].status, "conflict")
        self.assertEqual(self.view.comments[0x1000], "manual")
        self.runtime.decide(self.view, p.id, False)
        self.assertEqual(self.runtime.previews(self.view), ())

    def test_refresh_coalesces_and_includes_all_matching_split_panes(self):
        counts = [0, 0, 0]
        other = FakeView()
        other.session_id = 8
        other.handle = ctypes.pointer(ctypes.c_int(43))
        for index, data in enumerate((self.view, self.view, other)):
            def refresh(index=index):
                counts[index] += 1
            interface = SimpleNamespace(getData=lambda data=data: data, notifyRefresh=refresh)
            self.frames.append(SimpleNamespace(getCurrentViewInterface=lambda interface=interface: interface, refreshContents=refresh))
        self.runtime.changed(self.view)
        self.runtime.changed(self.view)
        self.assertEqual(len(self.callbacks), 1)
        self.callbacks[0]()
        self.assertEqual(counts, [1, 1, 0])

    def test_refresh_rebuilds_rendered_contents_instead_of_only_notifying(self):
        visible = []
        interface = SimpleNamespace(getData=lambda: self.view, notifyRefresh=lambda: None)
        frame = SimpleNamespace(getCurrentViewInterface=lambda: interface,
                                refreshContents=lambda: visible.append(tuple(self.runtime.previews(self.view))))
        self.frames.append(frame)
        proposal = self.stage()
        self.runtime.changed(self.view)
        self.callbacks[-1]()
        self.assertEqual([p.id for p in visible[-1]], [proposal.id])
        self.runtime.decide(self.view, proposal.id, False)
        self.callbacks[-1]()
        self.assertEqual(visible[-1], ())
        self.assertEqual(self.view.writes, 0)

    def test_native_tab_frames_refresh_when_absent_from_window_children(self):
        visible = []
        interface = SimpleNamespace(getData=lambda: self.view, notifyRefresh=lambda: None)
        frame = SimpleNamespace(getCurrentViewInterface=lambda: interface,
                                refreshContents=lambda: visible.append(True))
        tab = object()
        self.module.UIContext.allContexts = lambda: [SimpleNamespace(
            mainWindow=lambda: SimpleNamespace(findChildren=lambda _: []),
            getTabs=lambda: [tab], getAllViewFramesForTab=lambda t: [frame],
            getCurrentViewFrame=lambda: frame)]
        self.runtime.changed(self.view)
        self.callbacks[-1]()
        self.assertEqual(visible, [True])

    def test_deleted_frame_is_skipped_without_warning_or_losing_live_refresh(self):
        warnings, refreshed = [], []
        self.module.bn.log_warn = warnings.append
        class DeletedFrame:
            _qt_valid = False
            def getCurrentViewInterface(self):
                raise RuntimeError("libshiboken: Internal C++ object (binaryninjaui.ViewFrame) already deleted.")
        interface = SimpleNamespace(getData=lambda: self.view, notifyRefresh=lambda: refreshed.append(True))
        self.frames.extend([DeletedFrame(), SimpleNamespace(getCurrentViewInterface=lambda: interface, refreshContents=lambda: refreshed.append(True))])
        self.runtime.changed(self.view)
        self.callbacks[0]()
        self.assertEqual(refreshed, [True])
        self.assertEqual(warnings, [])

    def test_deleted_wrapper_race_is_quiet_but_unexpected_errors_are_reported(self):
        warnings = []
        self.module.bn.log_warn = warnings.append
        class Frame:
            def __init__(self, message):
                self.message = message
            def getCurrentViewInterface(self):
                raise RuntimeError(self.message)
        self.frames.extend([Frame("libshiboken: Internal C++ object (binaryninjaui.ViewFrame) already deleted."), Frame("unexpected refresh error")])
        self.runtime.changed(self.view)
        self.callbacks[0]()
        self.assertEqual(warnings, ["AI Review: view refresh failed: unexpected refresh error"])

    def test_closed_view_cancels_queued_refresh(self):
        self.runtime.changed(self.view)
        self.runtime.close_view(self.view)
        self.assertEqual(self.runtime._dirty_views, set())
        self.callbacks[0]()

    def test_status_prints_ready_state_and_endpoint_without_token(self):
        messages = []
        self.module.announce = messages.append
        self.runtime.print_status()
        self.assertIn(f"v{VERSION} enabled", messages[0])
        self.assertIn("Review proxy stopped", messages[0])
        self.runtime.proxy = SimpleNamespace(url="http://127.0.0.1:24643/mcp", token="secret-token", require_auth=True,
            connection_status=lambda: {"successful_initializations": 1, "clients": 1, "last_error": ""})
        messages.clear()
        self.runtime.print_status()
        self.assertIn(self.runtime.proxy.url, messages[0])
        self.assertNotIn(self.runtime.proxy.token, " ".join(messages))

    def test_render_status_reports_callbacks_and_placement_without_mutation(self):
        self.stage()
        messages = []
        self.module.announce = messages.append
        self.runtime.record_render("linear objects", detail="Language Representation Function Body")
        self.runtime.record_render("linear bodies", self.view.func, pending=1, placed=1)
        self.runtime.record_render("linear bodies", self.view.func, pending=0, placed=0)
        self.runtime.print_status()
        text = " ".join(messages)
        self.assertIn("1 unresolved proposals", text)
        self.assertIn("2 callbacks; function 0x1000", text)
        self.assertIn("1 proposals seen, 1 annotations placed", text)
        self.assertIn("Language Representation Function Body", text)
        self.assertEqual(self.view.writes, 0)


if __name__ == "__main__":
    unittest.main()
