"""Explicit native-tool policy and semantic write adapters (Binary Ninja 6.0)."""
import json
from pathlib import Path
import binaryninja as bn
from .backend import Backend, bind_function, required, text, type_text, type_state, protect_type_dependencies
from .core import Edit, ReviewError

READ_TOOLS = frozenset({
    "bn_analysis_status", "bn_binary_view_get_active", "bn_binary_view_info",
    "bn_binary_view_list", "bn_binary_view_triage", "bn_calling_convention_list",
    "bn_comment_get", "bn_data_at", "bn_data_variable_list", "bn_data_xrefs_from",
    "bn_data_xrefs_to", "bn_entry_point_list", "bn_export_list", "bn_function_basic_blocks",
    "bn_function_callees", "bn_function_callers", "bn_function_complexity",
    "bn_function_decompile", "bn_function_disassembly", "bn_function_il", "bn_function_info",
    "bn_function_list", "bn_function_prototype_get", "bn_function_search",
    "bn_function_stack_layout", "bn_function_xrefs_from", "bn_function_xrefs_to",
    "bn_import_list", "bn_memory_read", "bn_open_item_list", "bn_project_file_list",
    "bn_relocation_list", "bn_section_list", "bn_segment_list", "bn_string_list",
    "bn_symbol_list", "bn_symbol_list_at", "bn_type_info", "bn_type_list",
    "bn_type_search", "bn_type_xrefs_from", "bn_type_xrefs_to", "bn_variable_list",
})
WRITE_TOOLS = frozenset({
    "bn_comment_set", "bn_comment_delete", "bn_symbol_rename", "bn_symbol_define",
    "bn_symbol_undefine", "bn_function_prototype_set", "bn_variable_rename",
    "bn_variable_set_type", "bn_type_define", "bn_type_delete", "bn_type_rename",
    "bn_type_struct_create", "bn_type_struct_modify", "bn_type_union_create",
    "bn_type_union_modify", "bn_type_enum_create", "bn_type_enum_modify",
})
CONTROL_TOOLS = frozenset({"bn_binary_view_set_active"})


def symbol_state(symbol):
    return (symbol.type.name, symbol.short_name, symbol.full_name, symbol.raw_name,
            symbol.binding.name, str(symbol.namespace), symbol.ordinal, symbol.auto)


class NativeBackend(Backend):
    def __init__(self, view, arch=None):
        super().__init__(view)
        self.arch = arch

    def function(self, identifier):
        addr = self.view.parse_expression(text(identifier))
        exact = self.view.get_functions_at(addr)
        matches = exact
        if self.arch:
            matches = [f for f in matches if f.arch.name == self.arch]
        if not matches:
            if exact:
                architectures = ", ".join(sorted({f.arch.name for f in exact}))
                raise ReviewError(f"No function at {addr:#x} matches architecture {self.arch!r}. Available architectures: {architectures}.")
            containing = self.locate_function(identifier)["functions"]
            if containing:
                starts = ", ".join(f"{f['function']} ({f['arch']})" for f in containing[:10])
                raise ReviewError(f"{addr:#x} is not a function start. Containing function starts: {starts}. "
                                  "Pass the intended start as function; review_function_at resolves instruction addresses.")
            raise ReviewError(f"No analyzed function starts at {addr:#x} in this view. "
                              "Use review_function_at or bn_function_list to find a valid function start.")
        if len(matches) != 1:
            raise ReviewError("Function address must resolve unambiguously; specify arch when needed.")
        return bind_function(self.view, matches[0])

    def locate_function(self, identifier):
        """Return exact and enclosing functions; never choose or create a target."""
        addr = self.view.parse_expression(text(identifier))
        exact = self.view.get_functions_at(addr)
        containing = self.view.get_functions_containing(addr)
        output, seen = [], set()
        for match, functions in (("exact", exact), ("containing", containing)):
            for function in functions:
                key = (function.start, function.arch.name, function.platform.name)
                if key in seen or self.arch and function.arch.name != self.arch:
                    continue
                seen.add(key)
                output.append({"function": hex(function.start), "arch": function.arch.name,
                               "platform": function.platform.name, "name": function.name, "match": match})
        return {"address": hex(addr), "functions": output}

    def symbol(self, name, args):
        addr = self.view.parse_expression(text(required(args, "symbol")))
        def read():
            return tuple(sorted(symbol_state(s) for s in self.view.get_symbols(addr, 1)))
        before = read()
        before_text = json.dumps(before, indent=2)
        if name == "bn_symbol_define":
            typ = bn.SymbolType[args.get("type", "DataSymbol")]
            binding = bn.SymbolBinding[args.get("binding", "NoBinding")]
            namespace = bn.NameSpace(args.get("namespace", "").split("::")) if args.get("namespace") else None
            new_name = text(required(args, "name"))
            symbol = bn.Symbol(typ, addr, new_name, binding=binding, namespace=namespace,
                               ordinal=args.get("ordinal", 0))
            after = f"{typ.name} {new_name}"
            write = lambda: self.view.define_user_symbol(symbol)
        else:
            candidates = self.view.get_symbols(addr, 1)
            for key, attribute in (("name", "raw_name"), ("type", "type"),
                                   ("namespace", "namespace"), ("ordinal", "ordinal")):
                if key in args:
                    candidates = [s for s in candidates if
                                  (getattr(s, attribute).name if key == "type" else
                                   str(s.namespace) if key == "namespace" else getattr(s, attribute)) == args[key]]
            if len(candidates) != 1:
                raise ReviewError("Symbol selection is ambiguous or missing; supply name/type/namespace filters.")
            old = candidates[0]
            if name == "bn_symbol_undefine":
                if old.auto:
                    raise ReviewError("Only a user-defined symbol can be undefined.")
                after = "<user symbol removed; automatic symbol may become visible>"
                write = lambda: self.view.undefine_user_symbol(old)
            else:
                new_name = text(required(args, "newName"))
                new = bn.Symbol(old.type, addr, new_name, binding=old.binding,
                                namespace=old.namespace, ordinal=old.ordinal)
                after = new_name
                before_text = old.raw_name
                write = lambda: self.view.define_user_symbol(new)
        return [Edit(name, ("symbol", addr), f"{name.removeprefix('bn_').replace('_', ' ').title()} · {addr:#x}",
                     before_text, after, before, read, write, addr)]

    def parsed(self, args):
        return self.view.parse_types_from_string(text(required(args, "source")),
                                                options=args.get("options", []),
                                                include_dirs=args.get("includeDirs", []),
                                                import_dependencies=False)

    def type_definition(self, name, args):
        parsed = self.parsed(args)
        candidates = list(parsed.types.items())
        if name != "bn_type_define":
            expected_class = (bn.TypeClass.EnumerationTypeClass if "enum" in name
                              else bn.TypeClass.StructureTypeClass)
            candidates = [(n, t) for n, t in candidates if t.type_class == expected_class]
            if args.get("type"):
                candidates = [(n, t) for n, t in candidates if str(n) == args["type"]]
            if len(candidates) != 1:
                raise ReviewError("Source must select exactly one matching type.")
            typ = candidates[0][1]
            if "struct" in name and typ.structure.type != bn.StructureVariant.StructStructureType:
                raise ReviewError("Expected a struct definition.")
            if "union" in name and typ.structure.type != bn.StructureVariant.UnionStructureType:
                raise ReviewError("Expected a union definition.")
            exists = self.view.get_type_by_name(candidates[0][0]) is not None
            if (name.endswith("_create") and exists) or (name.endswith("_modify") and not exists):
                raise ReviewError("Create requires a new type; modify requires an existing type.")
        elif args.get("types"):
            selected = set(args["types"])
            candidates = [(n, t) for n, t in candidates if str(n) in selected]
            if {str(n) for n, _ in candidates} != selected:
                raise ReviewError("Selected types missing from parsed source.")
        edits = []
        for typ_name, typ in candidates:
            def read(typ_name=typ_name):
                return type_state(self.view, typ_name)
            before = read()
            edit = Edit("define_type", ("type", str(typ_name)), f"Type · {typ_name}",
                        type_text(self.view, self.view.get_type_by_name(typ_name), typ_name),
                        type_text(self.view, typ, typ_name), before, read,
                        lambda typ_name=typ_name, typ=typ: self.view.define_user_type(typ_name, typ))
            edits.append(protect_type_dependencies(self.view, edit, (typ,)))
        return edits

    def type_change(self, name, args):
        typ_name = text(required(args, "type"))
        if self.view.get_type_by_name(typ_name) is None:
            raise ReviewError("Type does not exist.")
        if self.view.is_type_auto_defined(typ_name):
            raise ReviewError("Only user-defined types can be deleted or renamed.")
        if name == "bn_type_rename":
            new = text(required(args, "newType"))
            if self.view.get_type_by_name(new) is not None:
                raise ReviewError("Destination type name already exists.")
            write = lambda: self.view.rename_type(typ_name, new)
            after = type_text(self.view, self.view.get_type_by_name(typ_name), new)
        else:
            write = lambda: self.view.undefine_user_type(typ_name)
            after = "<user type removed>"
        def read():
            state = type_state(self.view, typ_name)
            return (state, type_state(self.view, new)) if name == "bn_type_rename" else state
        before = read()
        return [Edit(name, ("type", typ_name), f"Type · {typ_name}",
                     type_text(self.view, self.view.get_type_by_name(typ_name), typ_name), after,
                     before, read, write)]

    def request_native(self, name, args):
        if name in ("bn_comment_set", "bn_comment_delete"):
            addr = self.view.parse_expression(text(required(args, "comment")))
            return [self.comment(addr, "" if name.endswith("delete") else args.get("text"))]
        if name.startswith("bn_symbol_"):
            return self.symbol(name, args)
        if name == "bn_function_prototype_set":
            return [self.function_edit(required(args, "function"), "function_type", required(args, "prototype"))]
        if name == "bn_variable_rename":
            return [self.variable(required(args, "function"), required(args, "variable"),
                                  "variable_name", required(args, "newName"))]
        if name == "bn_variable_set_type":
            if bool(args.get("definition")) == bool(args.get("source")):
                raise ReviewError("Specify exactly one of definition or source.")
            if args.get("source"):
                parsed = self.parsed(args)
                candidates = list(parsed.types.items()) + list(parsed.variables.items()) + list(parsed.functions.items())
                if args.get("type"):
                    candidates = [(n, t) for n, t in candidates if str(n) == args["type"]]
                if len(candidates) != 1:
                    raise ReviewError("Source must select exactly one variable type.")
                typ = candidates[0][1]
                edit = self.variable(required(args, "function"), required(args, "variable"),
                                     "variable_type", "", parsed_type=typ)
            else:
                edit = self.variable(required(args, "function"), required(args, "variable"),
                                     "variable_type", args["definition"])
            return [edit]
        if name in ("bn_type_delete", "bn_type_rename"):
            return self.type_change(name, args)
        if name.startswith("bn_type_"):
            return self.type_definition(name, args)
        raise ReviewError("Unsupported write tool; request blocked.")
