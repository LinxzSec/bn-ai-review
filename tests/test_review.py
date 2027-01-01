"""Run with: python3 -m unittest discover -s tests -v (from plugin directory)."""
from contextlib import contextmanager
from copy import deepcopy
from enum import Enum
import importlib
import json
import re
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
bn = ModuleType("binaryninja")
bn.core_ui_enabled = lambda: False
bn.log_warn = lambda *_: None
bn.TypeClass = Enum("TypeClass", ["FunctionTypeClass", "StructureTypeClass", "EnumerationTypeClass", "IntegerTypeClass", "NamedTypeReferenceClass", "FragmentTypeClass"])
bn.StructureVariant = Enum("StructureVariant", ["StructStructureType", "UnionStructureType"])
bn.SymbolType = Enum("SymbolType", ["FunctionSymbol", "DataSymbol"])
bn.SymbolBinding = Enum("SymbolBinding", ["NoBinding", "GlobalBinding"])
bn.NameSpace = lambda items: "::".join(items)
sys.modules["binaryninja"] = bn

from bn_ai_review.core import Edit, ReviewQueue, ReviewError
from bn_ai_review.native import NativeBackend, READ_TOOLS, WRITE_TOOLS
from bn_ai_review.backend import Backend, type_dependencies
from bn_ai_review.proxy import NativeSession, ReviewProxy, CATALOG, validate, table_rows, result
from bn_ai_review.diagnostics import VERSION


class FakeType:
    def __init__(self, value="int32_t", kind=None, children=()):
        self.value = value
        self.type_class = kind or bn.TypeClass.IntegerTypeClass
        self.structure = SimpleNamespace(type=bn.StructureVariant.StructStructureType)
        self.children = list(children)
        self.registered_name = None
        self.base_structures = []
    def get_lines(self, view, name, collapsed=False):
        return [SimpleNamespace(tokens=[SimpleNamespace(text=self.value)])]
    def __str__(self):
        return self.value


class FakeNamedType(FakeType):
    def __init__(self, name):
        super().__init__(name, bn.TypeClass.NamedTypeReferenceClass)
        self.name = name


class FakeSymbol:
    def __init__(self, typ, addr, name, full_name=None, raw_name=None, binding=None, namespace=None, ordinal=0, auto=False):
        self.type, self.address = typ, addr
        self.short_name = self.name = name
        self.full_name, self.raw_name = full_name or name, raw_name or name
        self.binding = binding or bn.SymbolBinding.NoBinding
        self.namespace, self.ordinal, self.auto = namespace or "", ordinal, auto


bn.Symbol = FakeSymbol


class FakeView:
    def __init__(self):
        self.types = {}
        self.comments = {}
        self.symbols = [FakeSymbol(bn.SymbolType.FunctionSymbol, 0x1000, "sub_1000", auto=True)]
        self.vars = [SimpleNamespace(identifier=9, name="var_8", type=FakeType(), user=False)]
        self.func = SimpleNamespace(start=0x1000, arch=SimpleNamespace(name="x86_64"),
                                    platform=SimpleNamespace(name="linux-x86_64"),
                                    name="sub_1000", comment="", type=FakeType("int32_t fn()", bn.TypeClass.FunctionTypeClass),
                                    vars=self.vars)
        self.func.set_user_type = lambda typ: setattr(self.func, "type", typ)
        self.func.is_var_user_defined = lambda var: var.user
        def create(var, typ, name):
            var.type, var.name, var.user = typ, name, True
        self.func.create_user_var = create
        self.file = self
        self.parser_calls = []
        self.writes = 0
        self.undo = None
        self.fail_define = False
    def begin_undo_actions(self, anonymous_allowed):
        self.undo = deepcopy((self.comments, self.symbols, self.types,
                              [(v.name, v.type, v.user) for v in self.vars], self.func.type))
        return "undo"
    def commit_undo_actions(self, key):
        self.undo = None
    def revert_undo_actions(self, key):
        self.comments, self.symbols, self.types, variables, self.func.type = self.undo
        for var, state in zip(self.vars, variables):
            var.name, var.type, var.user = state
        self.undo = None
    def update_analysis(self):
        pass
    def parse_expression(self, expression):
        return 0x1000 if expression == "sub_1000" else int(expression, 16)
    def is_valid_offset(self, addr):
        return 0x1000 <= addr < 0x2000
    def get_functions_at(self, addr):
        return [self.func] if addr == 0x1000 else []
    def get_function_at(self, addr, plat=None):
        # The native API takes a Platform here, never an Architecture.
        if plat is self.func.arch:
            raise TypeError("expected LP_BNPlatform instance instead of LP_BNArchitecture")
        return self.func if addr == 0x1000 and (plat is None or plat is self.func.platform) else None
    def get_comment_at(self, addr):
        return self.comments.get(addr, "")
    def set_comment_at(self, addr, value):
        self.writes += 1
        self.comments[addr] = value
    def get_symbols(self, addr, length):
        return [s for s in self.symbols if s.address == addr]
    def define_user_symbol(self, symbol):
        self.writes += 1
        self.symbols = [symbol]
    def undefine_user_symbol(self, symbol):
        self.writes += 1
        self.symbols.remove(symbol)
    def get_type_by_name(self, name):
        return self.types.get(str(name))
    def get_type_id(self, name):
        return str(name) if str(name) in self.types else ""
    def is_type_auto_defined(self, name):
        return False
    def define_user_type(self, name, typ):
        self.writes += 1
        self.types[str(name)] = typ
        if self.fail_define:
            raise RuntimeError("Injected failure")
    def parse_type_string(self, value, import_dependencies=True):
        self.parser_calls.append(import_dependencies)
        kind = bn.TypeClass.FunctionTypeClass if "(" in value else bn.TypeClass.IntegerTypeClass
        references = [FakeNamedType(name) for name in self.types if re.search(r"\b" + re.escape(name) + r"\b", value)]
        return FakeType(value, kind, references), ""
    def parse_types_from_string(self, value, options=None, include_dirs=None, import_dependencies=True):
        self.parser_calls.append(import_dependencies)
        typ = FakeType(value, bn.TypeClass.StructureTypeClass)
        name = re.search(r"(?:struct|union|enum)\s+(\w+)", value).group(1)
        return SimpleNamespace(types={name: typ}, variables={}, functions={})
    def undefine_user_type(self, name):
        self.types.pop(name, None)
    def rename_type(self, old, new):
        self.types[new] = self.types.pop(old)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.view = FakeView()
        self.backend = NativeBackend(self.view)
        self.queue = ReviewQueue(self.backend.transaction)

    def stage(self, tool="bn_comment_set", args=None):
        return self.queue.stage(self.backend.request_native(tool, args or {"comment": "0x1000", "text": "proposed"}))

    def test_stage_and_reject_never_write(self):
        proposal = self.stage()
        self.assertEqual(self.view.writes, 0)
        self.queue.reject(proposal.id)
        self.assertEqual(self.view.writes, 0)
        self.assertEqual(self.view.get_comment_at(0x1000), "")

    def test_accept_and_idempotent_decision(self):
        proposal = self.stage()
        self.assertEqual(self.queue.accept(proposal.id).status, "accepted")
        self.queue.accept(proposal.id)
        self.assertEqual(self.view.writes, 1)

    def test_stale_proposal_preserves_manual_edit(self):
        proposal = self.stage()
        self.view.comments[0x1000] = "manual"
        self.assertEqual(self.queue.accept(proposal.id).status, "conflict")
        self.assertEqual(self.view.get_comment_at(0x1000), "manual")
        self.assertEqual(self.view.writes, 0)

    def test_retry_is_deduplicated(self):
        self.assertIs(self.stage(), self.stage())

    def test_close_expires_and_releases(self):
        proposal = self.stage()
        self.queue.close()
        self.assertEqual(self.queue.accept(proposal.id).status, "expired")
        self.assertIsNone(proposal.edits[0].write)
        with self.assertRaises(ReviewError):
            self.stage()

    def test_batch_rollback(self):
        edits = self.backend.request_native("bn_comment_set", {"comment": "0x1000", "text": "first"})
        def fail():
            raise RuntimeError("Injected failure")
        edits.append(Edit("fail", ("fail",), "failure", "", "", "", lambda: "", fail))
        proposal = self.queue.stage(edits)
        self.assertEqual(self.queue.accept(proposal.id).status, "failed")
        self.assertEqual(self.view.get_comment_at(0x1000), "")

    def test_batch_preflight_before_any_write(self):
        edits = self.backend.request_native("bn_comment_set", {"comment": "0x1000", "text": "first"})
        edits += self.backend.request_native("bn_comment_set", {"comment": "0x1001", "text": "second"})
        proposal = self.queue.stage(edits)
        self.view.comments[0x1001] = "manual"
        self.assertEqual(self.queue.accept(proposal.id).status, "conflict")
        self.assertEqual(self.view.writes, 0)

    def test_two_proposals_same_field_conflict(self):
        first = self.stage()
        second = self.stage(args={"comment": "0x1000", "text": "other"})
        self.queue.accept(first.id)
        self.assertEqual(self.queue.accept(second.id).status, "conflict")

    def test_type_parse_does_not_import_and_defers_definition(self):
        proposal = self.stage("bn_type_define", {"source": "struct Packet {int x;};"})
        self.assertEqual(self.view.parser_calls, [False])
        self.assertEqual(self.view.types, {})
        self.queue.accept(proposal.id)
        self.assertIn("Packet", self.view.types)

    def test_referenced_type_conflict(self):
        self.view.types["Packet"] = FakeType("struct Packet {int x;}")
        proposal = self.stage("bn_function_prototype_set", {"function": "0x1000", "prototype": "Packet* fn()"})
        self.view.types["Packet"] = FakeType("struct Packet {char* x;}")
        self.assertEqual(self.queue.accept(proposal.id).status, "conflict")

    def test_fresh_dependencies_are_not_deduplicated_against_stale_proposal(self):
        self.view.types["Packet"] = FakeType("struct Packet {int x;}")
        args = {"function": "0x1000", "prototype": "Packet* fn()"}
        old = self.stage("bn_function_prototype_set", args)
        self.view.types["Packet"] = FakeType("struct Packet {char* x;}")
        fresh = self.stage("bn_function_prototype_set", args)
        self.assertIsNot(old, fresh)
        self.assertEqual(self.queue.accept(old.id).status, "conflict")
        self.assertEqual(self.queue.accept(fresh.id).status, "accepted")

    def test_variable_rename_preserves_manual_type_change(self):
        proposal = self.stage("bn_variable_rename", {"function": "0x1000", "variable": "var_8", "newName": "packet"})
        self.view.vars[0].type = FakeType("char *")
        self.assertEqual(self.queue.accept(proposal.id).status, "accepted")
        self.assertEqual((self.view.vars[0].name, str(self.view.vars[0].type)), ("packet", "char *"))

    def test_variable_type_preserves_manual_rename(self):
        proposal = self.stage("bn_variable_set_type", {"function": "0x1000", "variable": "var_8", "definition": "char *"})
        self.view.vars[0].name = "manual_name"
        self.assertEqual(self.queue.accept(proposal.id).status, "accepted")
        self.assertEqual((self.view.vars[0].name, str(self.view.vars[0].type)), ("manual_name", "char *"))

    def test_variable_same_field_changes_still_conflict(self):
        for kind in ("name", "type"):
            with self.subTest(kind=kind):
                self.setUp()
                tool, args = (("bn_variable_rename", {"newName": "packet"}) if kind == "name"
                              else ("bn_variable_set_type", {"definition": "char *"}))
                p = self.stage(tool, dict(function="0x1000", variable="var_8", **args))
                if kind == "name":
                    self.view.vars[0].name = "manual"
                else:
                    self.view.vars[0].type = FakeType("uint64_t")
                self.assertEqual(self.queue.accept(p.id).status, "conflict")

    def test_variable_type_uses_readonly_parser(self):
        proposal = self.stage("bn_variable_set_type", {"function": "0x1000", "variable": "var_8", "definition": "char *"})
        self.assertEqual(self.view.parser_calls, [False])
        self.assertEqual(str(self.view.vars[0].type), "int32_t")
        self.queue.accept(proposal.id)
        self.assertEqual(str(self.view.vars[0].type), "char *")

    def test_function_binding_preserves_platform_and_does_not_follow_renamed_symbol(self):
        func, resolve = self.backend.function("sub_1000")
        func.name = "renamed"
        self.assertIs(resolve(), func)
        func.platform = SimpleNamespace(name="other-platform")
        with self.assertRaisesRegex(ReviewError, "no longer exists"):
            resolve()

    def test_generic_backend_function_lookup_uses_native_expression_and_platform(self):
        edit = Backend(self.view).function_edit("sub_1000", "function_name", "decode")
        self.assertEqual(edit.read(), "sub_1000")
        edit.write()
        self.assertEqual(self.view.func.name, "decode")

    def test_variable_index_hint_cannot_disambiguate_duplicate_names(self):
        self.view.vars.append(SimpleNamespace(identifier=10, name="var_8", type=FakeType(), user=False))
        with self.assertRaisesRegex(ReviewError, "unambiguously"):
            self.stage("bn_variable_rename", {"function": "0x1000", "variable": "var_8", "newName": "packet", "index": 296})

    def test_accepting_rename_and_type_on_one_variable_in_either_order(self):
        for first_kind in ("name", "type"):
            with self.subTest(first=first_kind):
                self.setUp()
                rename = self.stage("bn_variable_rename", {"function": "0x1000", "variable": "var_8", "newName": "packet"})
                typ = self.stage("bn_variable_set_type", {"function": "0x1000", "variable": "var_8", "definition": "char *"})
                order = (rename, typ) if first_kind == "name" else (typ, rename)
                self.assertEqual([self.queue.accept(p.id).status for p in order], ["accepted", "accepted"])
                self.assertEqual((self.view.vars[0].name, str(self.view.vars[0].type)), ("packet", "char *"))

    def test_independent_type_definition_does_not_stale_function_signature(self):
        signature = self.stage("bn_function_prototype_set", {"function": "0x1000", "prototype": "int fn()"})
        typ = self.stage("bn_type_define", {"source": "struct Packet {int x;};"})
        self.assertEqual(self.queue.accept(typ.id).status, "accepted")
        self.assertEqual(self.queue.accept(signature.id).status, "accepted")

    def test_independent_named_type_definitions_accept_in_sequence(self):
        first = self.stage("bn_type_define", {"source": "struct Packet {int x;};"})
        second = self.stage("bn_type_define", {"source": "struct Other {int y;};"})
        self.assertEqual([self.queue.accept(p.id).status for p in (first, second)], ["accepted", "accepted"])

    def test_unrelated_manual_type_change_does_not_stale_primitive_signature(self):
        p = self.stage("bn_function_prototype_set", {"function": "0x1000", "prototype": "int fn()"})
        self.view.types["Other"] = FakeType("struct Other {int x;}")
        self.assertEqual(self.queue.accept(p.id).status, "accepted")

    def test_independent_type_rename_and_deletion_accept(self):
        self.view.types.update(Packet=FakeType("int"), Other=FakeType("char"))
        rename = self.stage("bn_type_rename", {"type": "Packet", "newType": "Message"})
        delete = self.stage("bn_type_delete", {"type": "Other"})
        self.assertEqual([self.queue.accept(p.id).status for p in (rename, delete)], ["accepted", "accepted"])
        self.assertEqual(set(self.view.types), {"Message"})

    def test_type_rename_destination_and_definition_changes_still_conflict(self):
        for change in ("destination", "source"):
            with self.subTest(change=change):
                self.setUp()
                self.view.types["Packet"] = FakeType("int")
                p = self.stage("bn_type_rename", {"type": "Packet", "newType": "Message"})
                self.view.types["Message" if change == "destination" else "Packet"] = FakeType("char")
                self.assertEqual(self.queue.accept(p.id).status, "conflict")
                self.assertIn("Packet", self.view.types)

    def test_named_type_dependency_walk_is_transitive_cyclic_and_includes_bases(self):
        packet = FakeType("struct Packet {Meta* meta;}", bn.TypeClass.StructureTypeClass, [FakeNamedType("Meta")])
        meta = FakeType("struct Meta {Packet* owner;}", bn.TypeClass.StructureTypeClass, [FakeNamedType("Packet")])
        packet.base_structures = [SimpleNamespace(type=FakeNamedType("Base"))]
        self.view.types.update(Packet=packet, Meta=meta, Base=FakeType("int"), Unrelated=FakeType("char"))
        roots = [FakeType("Packet*", children=[FakeNamedType("Packet")])]
        before = type_dependencies(self.view, roots)
        self.assertEqual({name for name, _ in before}, {"Packet", "Meta", "Base"})
        self.view.types["Unrelated"] = FakeType("double")
        self.assertEqual(type_dependencies(self.view, roots), before)
        self.view.types["Base"] = FakeType("char *")
        self.assertNotEqual(type_dependencies(self.view, roots), before)

    def test_variable_source_type_preserves_rename_and_guards_actual_dependencies(self):
        self.view.types["Packet"] = FakeType("struct Packet {int x;}")
        parsed = FakeType("Packet*", children=[FakeNamedType("Packet")])
        calls = []
        def parse(value, **kwargs):
            calls.append(kwargs["import_dependencies"])
            return SimpleNamespace(types={}, variables={"v": parsed}, functions={})
        self.view.parse_types_from_string = parse
        args = {"function": "0x1000", "variable": "var_8", "source": "Packet* v;"}
        p = self.stage("bn_variable_set_type", args)
        self.view.vars[0].name = "manual_name"
        self.assertEqual(self.queue.accept(p.id).status, "accepted")
        self.assertEqual((self.view.vars[0].name, str(self.view.vars[0].type)), ("manual_name", "Packet*"))
        self.assertEqual(calls, [False])

        self.view.vars[0].type = FakeType("int")
        p = self.stage("bn_variable_set_type", dict(args, variable="manual_name"))
        self.view.types["Packet"] = FakeType("struct Packet {char* x;}")
        self.assertEqual(self.queue.accept(p.id).status, "conflict")
        self.assertEqual(str(self.view.vars[0].type), "int")

    def test_function_signature_target_change_still_conflicts(self):
        p = self.stage("bn_function_prototype_set", {"function": "0x1000", "prototype": "int fn()"})
        self.view.func.type = FakeType("char* fn()", bn.TypeClass.FunctionTypeClass)
        self.assertEqual(self.queue.accept(p.id).status, "conflict")
        self.assertEqual(str(self.view.func.type), "char* fn()")
        self.assertIn("Function Type", p.error)

    def test_symbol_rename_preserves_metadata(self):
        old = self.view.symbols[0]
        old.namespace, old.ordinal, old.binding = "ns", 7, bn.SymbolBinding.GlobalBinding
        proposal = self.stage("bn_symbol_rename", {"symbol": "0x1000", "newName": "decode"})
        self.assertEqual(self.view.symbols[0].raw_name, "sub_1000")
        self.queue.accept(proposal.id)
        new = self.view.symbols[0]
        self.assertEqual((new.raw_name, new.namespace, new.ordinal, new.binding),
                         ("decode", "ns", 7, bn.SymbolBinding.GlobalBinding))

    def test_unknown_mutation_blocked(self):
        with self.assertRaises(ReviewError):
            self.backend.request_native("bn_memory_write", {})

    def test_duplicate_batch_target_rejected(self):
        with self.assertRaises(ReviewError):
            self.queue.stage(self.backend.request_native("bn_comment_set", {"comment": "0x1000", "text": "x"}) * 2)

    def test_queue_limit(self):
        self.queue.max_pending = 1
        self.stage()
        with self.assertRaises(ReviewError):
            self.stage(args={"comment": "0x1000", "text": "different"})


class PolicyTests(unittest.TestCase):
    def test_native_union_types_accept_integer_and_expression_lengths(self):
        for length in (64, "0x40"):
            validate({"start": "0x1000", "length": length}, CATALOG["bn_function_list"])

    def test_native_union_types_reject_booleans_arrays_and_float_lengths(self):
        for length in (True, [], 1.5):
            with self.assertRaises(ReviewError):
                validate({"start": "0x1000", "length": length}, CATALOG["bn_function_list"])

    def test_initialize_checks_native_schema_before_extending_proxy_schema(self):
        session = NativeSession("http://127.0.0.1:24642/mcp")
        original = {"name": "bn_variable_rename", "inputSchema": deepcopy(CATALOG["bn_variable_rename"])}
        changed = {"name": "bn_variable_set_type", "inputSchema": deepcopy(CATALOG["bn_variable_set_type"])}
        changed["inputSchema"]["properties"]["unexpected"] = {"type": "string"}
        def rpc(method, params=None, notification=False):
            if method == "initialize":
                self.assertEqual(params["capabilities"], {})
                return {"result": {"protocolVersion": "2025-03-26"}}
            if method == "tools/list":
                return {"result": {"tools": [original, changed]}}
            return {}
        session.rpc = rpc
        response = session.initialize({"capabilities": {"sampling": {}}, "protocolVersion": "2025-03-26"})
        self.assertEqual(response["serverInfo"]["version"], VERSION)
        self.assertIn("bn_variable_rename", session.tools)
        self.assertNotIn("bn_variable_set_type", session.tools)
        self.assertIn("index", session.descriptors()[0]["inputSchema"]["properties"])
        self.assertNotIn("index", original["inputSchema"]["properties"])

    def test_variable_index_hint_rejects_invalid_types_and_ranges(self):
        session = NativeSession("http://127.0.0.1:24642/mcp")
        session.tools = {"bn_variable_rename": {}}
        session.context = {"handle": "view_1"}
        session.rpc = lambda *_: self.fail("Invalid arguments must fail before upstream I/O")
        for index in (-1, True, "296", 1.5):
            with self.subTest(index=index), self.assertRaises(ReviewError):
                session.call("bn_variable_rename", {"function": "0x1000", "variable": "var_8", "newName": "packet", "index": index},
                             lambda *_: self.fail("Must not stage"), lambda _: [])

    def test_required_null_is_rejected(self):
        with self.assertRaises(ReviewError):
            validate({"function": None, "variable": "var_8", "newName": "packet"}, CATALOG["bn_variable_rename"])

    def test_variable_index_hint_is_advertised_and_not_forwarded_as_a_selector(self):
        for tool, extra in (("bn_variable_rename", {"newName": "packet"}),
                            ("bn_variable_set_type", {"definition": "char *"})):
            with self.subTest(tool=tool):
                session = NativeSession("http://127.0.0.1:24642/mcp")
                session.tools = {tool: {"name": tool, "inputSchema": CATALOG[tool]}}
                session.context = {"handle": "view_1"}
                calls, staged = [], []
                def rpc(method, params):
                    calls.append(params["name"])
                    return {"result": result({"binaryView": {"handle": "view_1"}, "warnings": []})}
                session.rpc = rpc
                def stage(ctx, name, args):
                    staged.append(args)
                    return SimpleNamespace(summary=lambda: {"status": "pending"})
                descriptor = session.descriptors()[0]
                self.assertIn("index", descriptor["inputSchema"]["properties"])
                self.assertNotIn("index", CATALOG[tool]["properties"])
                args = dict(function="0x1000", variable="var_8", index=296, **extra)
                response = session.call(tool, args, stage, lambda _: [])
                self.assertEqual(calls, ["bn_binary_view_get_active"])
                self.assertNotIn("index", staged[0])
                self.assertIn("index", " ".join(response["structuredContent"]["warnings"]))
                self.assertFalse(response["structuredContent"]["applied"])
                self.assertEqual(args["index"], 296)

    def test_native_optional_nulls_are_accepted_and_omitted_from_staging(self):
        session = NativeSession("http://127.0.0.1:24642/mcp")
        session.tools = {"bn_variable_rename": {}}
        session.context = {"handle": "view_1"}
        session.rpc = lambda *_: {"result": result({"binaryView": {"handle": "view_1"}, "warnings": []})}
        staged = []
        def stage(ctx, name, args):
            staged.append(args)
            return SimpleNamespace(summary=lambda: {"status": "pending"})
        session.call("bn_variable_rename", {"function": "0x1000", "variable": "var_8", "newName": "packet", "arch": None,
                     "skipAnalysisUpdate": None}, stage, lambda _: [])
        self.assertNotIn("arch", staged[0])
        self.assertNotIn("skipAnalysisUpdate", staged[0])

    def test_unknown_argument_error_names_the_field(self):
        with self.assertRaisesRegex(ReviewError, "unknown argument.*save"):
            validate({"comment": "0x1000", "text": "x", "save": True}, CATALOG["bn_comment_set"])

    def test_known_tool_catalog_covers_policy(self):
        self.assertFalse((READ_TOOLS | WRITE_TOOLS) - CATALOG.keys())
        self.assertFalse(READ_TOOLS & WRITE_TOOLS)

    def test_unknown_args_and_bad_types_blocked(self):
        for args in ({"comment": "0x1000", "text": "x", "save": True}, {"comment": 4096, "text": "x"}, {}):
            with self.assertRaises(ReviewError):
                validate(args, CATALOG["bn_comment_set"])

    def test_bool_is_not_integer(self):
        with self.assertRaises(ReviewError):
            validate({"limit": True}, CATALOG["bn_function_list"])

    def test_remote_upstream_rejected(self):
        with self.assertRaises(ReviewError):
            NativeSession("https://example.com/mcp")

    def test_mutation_never_forwarded(self):
        session = NativeSession("http://127.0.0.1:24642/mcp")
        session.tools = {"bn_comment_set": {"inputSchema": CATALOG["bn_comment_set"]}}
        session.context = {"handle": "view_1"}
        forwarded = []
        def rpc(method, params):
            forwarded.append(params["name"])
            return {"result": result({"binaryView": {"handle": "view_1"}, "warnings": []})}
        session.rpc = rpc
        proposal = SimpleNamespace(summary=lambda: {"proposal_id": "queued", "status": "pending"})
        output = session.call("bn_comment_set", {"comment": "0x1000", "text": "x"}, lambda *_: proposal, lambda *_: [])
        self.assertEqual(forwarded, ["bn_binary_view_get_active"])
        self.assertFalse(output["structuredContent"]["applied"])

    def test_no_agent_accept_api(self):
        session = NativeSession("http://127.0.0.1:24642/mcp")
        for name in ("review_accept", "bn_open_item_save", "bn_section_modify", "bn_type_parse"):
            with self.assertRaises(ReviewError):
                session.call(name, {}, lambda *_: None, lambda *_: [])

    def test_view_mismatch_blocked(self):
        session = NativeSession("http://127.0.0.1:24642/mcp")
        session.tools = {"bn_comment_set": {}}
        session.context = {"handle": "view_1"}
        session.rpc = lambda *_: {"result": result({"binaryView": {"handle": "view_2"}, "warnings": []})}
        with self.assertRaises(ReviewError):
            session.call("bn_comment_set", {"comment": "0x1000", "text": "x"}, lambda *_: self.fail("Must not stage"), lambda *_: [])

    def test_uncreated_view_selection_blocked(self):
        session = NativeSession("http://127.0.0.1:24642/mcp")
        session.tools = {"bn_binary_view_set_active": {}}
        session.rpc = lambda *_: {"result": {"content": [{"type": "text", "text":
            "| binaryView | created |\n| --- | --- |\n| view_2 | false |"}]}}
        with self.assertRaises(ReviewError):
            session.call("bn_binary_view_set_active", {"binaryView": "view_2"}, lambda *_: None, lambda *_: [])


if __name__ == "__main__":
    unittest.main()
