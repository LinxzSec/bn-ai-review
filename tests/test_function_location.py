"""Recover function starts without treating an instruction address as a target."""
from copy import deepcopy
from types import SimpleNamespace
import unittest

from test_review import FakeView
from bn_ai_review.core import ReviewError
from bn_ai_review.native import NativeBackend


class FunctionLocationTests(unittest.TestCase):
    def setUp(self):
        self.view = FakeView()
        self.view.get_functions_containing = lambda address: [self.view.func] if 0x1000 <= address < 0x1080 else []
        self.adapter = NativeBackend(self.view)

    def test_interior_address_error_names_exact_start_without_staging(self):
        with self.assertRaisesRegex(ReviewError, "not a function start.*0x1000"):
            self.adapter.function("0x1020")
        self.assertEqual(self.view.writes, 0)

    def test_arch_does_not_make_an_interior_address_a_start(self):
        with self.assertRaisesRegex(ReviewError, "not a function start.*0x1000"):
            NativeBackend(self.view, "x86_64").function("0x1020")

    def test_missing_function_is_distinct_from_arch_ambiguity(self):
        with self.assertRaisesRegex(ReviewError, "No analyzed function starts at 0x2000"):
            self.adapter.function("0x2000")

    def test_wrong_arch_lists_architecture_of_exact_match(self):
        with self.assertRaisesRegex(ReviewError, "architecture.*aarch64.*x86_64"):
            NativeBackend(self.view, "aarch64").function("0x1000")

    def test_location_helper_returns_containing_start_without_binding_or_writes(self):
        result = self.adapter.locate_function("0x1020")
        self.assertEqual(result["address"], "0x1020")
        self.assertEqual(result["functions"], [{"function": "0x1000", "arch": "x86_64", "platform": "linux-x86_64",
            "name": "sub_1000", "match": "containing"}])
        self.assertEqual(self.view.writes, 0)

    def test_location_helper_marks_exact_matches_and_returns_empty_for_gaps(self):
        self.assertEqual(self.adapter.locate_function("0x1000")["functions"][0]["match"], "exact")
        self.assertEqual(self.adapter.locate_function("0x2000")["functions"], [])

    def test_location_helper_keeps_ambiguous_candidates_and_filters_arch(self):
        alternate = deepcopy(self.view.func)
        alternate.arch.name = "aarch64"
        alternate.platform.name = "linux-aarch64"
        self.view.get_functions_containing = lambda _: [self.view.func, alternate]
        self.assertEqual(len(self.adapter.locate_function("0x1020")["functions"]), 2)
        choices = NativeBackend(self.view, "aarch64").locate_function("0x1020")["functions"]
        self.assertEqual(len(choices), 1)
        self.assertEqual(choices[0]["arch"], "aarch64")


if __name__ == "__main__":
    unittest.main()
