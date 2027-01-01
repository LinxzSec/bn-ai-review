"""Visible startup and named-log lifecycle messages."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from test_review import bn
from bn_ai_review.diagnostics import VERSION, startup, announce, probe_inline
from bn_ai_review.inline import ACTION_MARKER
from bn_ai_review.core import ReviewError


class DiagnosticsTests(unittest.TestCase):
    def test_core_probe_reads_cursor_output_and_never_decides_or_writes(self):
        function = SimpleNamespace(start=0x1000)
        layer, root = object(), object()
        calls = []
        token = SimpleNamespace(type=9, typeNames=[ACTION_MARKER, "a" * 32], value=int("a" * 16, 16), text="[Accept]")
        class Cursor:
            def __init__(self, obj):
                self.index = 0
                self.valid = True
                self.current_object = SimpleNamespace(identifier=SimpleNamespace(name="Language Representation Function Body"))
                calls.append(("cursor", obj))
            def add_render_layer(self, item):
                calls.append(("layer", item))
            def seek_to_begin(self):
                calls.append(("begin",))
            @property
            def lines(self):
                return [SimpleNamespace(contents=SimpleNamespace(tokens=[token]))]
            def next(self):
                return False
        render = ModuleType("bn_ai_review.render")
        render.ReviewRenderLayer = SimpleNamespace(name="AI Review Inline")
        render.is_review_line = lambda _: True
        def create(func, language):
            calls.append(("root", func, language))
            return root
        with patch.dict("sys.modules", {"bn_ai_review.render": render}), \
             patch.object(bn, "RenderLayer", {"AI Review Inline": layer}, create=True), \
             patch.object(bn, "LinearViewObject", SimpleNamespace(single_function_language_representation=create), create=True), \
             patch.object(bn, "LinearViewCursor", Cursor, create=True), \
             patch.object(bn, "InstructionTextTokenType", SimpleNamespace(AnnotationToken=9), create=True):
            view = SimpleNamespace(get_functions_containing=lambda _: [function])
            result = probe_inline(view, 0x1010)
        self.assertEqual(result["review_rows"], 1)
        self.assertEqual(result["legacy_actions"], [("a" * 32, "accept")])
        self.assertEqual(result["controls"], "Qt code-pane review card")
        self.assertEqual(result["database_writes"], 0)
        self.assertEqual(calls, [("root", function, "Pseudo C"), ("cursor", root), ("layer", layer), ("begin",)])

    def test_core_probe_rejects_ambiguous_function_before_cursor_creation(self):
        with self.assertRaisesRegex(ReviewError, "exactly one"):
            probe_inline(SimpleNamespace(get_functions_containing=lambda _: [object(), object()]), 0x1000)

    def test_startup_is_printed_and_logged_with_version_and_state(self):
        output, messages = StringIO(), []
        with patch.object(bn, "log_info", lambda text, logger="": messages.append((text, logger)), create=True):
            with redirect_stdout(output):
                startup()
        self.assertIn(f"[AI Review] v{VERSION} enabled", output.getvalue())
        self.assertIn("Sidebar and inline decompiler review", output.getvalue())
        self.assertIn("Review proxy is stopped", output.getvalue())
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0][1], "AI Review")
        metadata = json.loads((Path(__file__).resolve().parents[1] / "plugin.json").read_text())
        self.assertEqual(metadata["version"], VERSION)

    def test_warning_is_also_printed_and_uses_named_warning_logger(self):
        output, messages = StringIO(), []
        with patch.object(bn, "log_warn", lambda text, logger="": messages.append((text, logger))):
            with redirect_stdout(output):
                announce("Review proxy could not start: occupied port", level="warning")
        self.assertIn("[AI Review] Review proxy could not start", output.getvalue())
        self.assertEqual(messages, [("Review proxy could not start: occupied port", "AI Review")])


if __name__ == "__main__":
    unittest.main()
