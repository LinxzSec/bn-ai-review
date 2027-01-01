"""Build read-only previews and narrowly scoped, undoable Binary Ninja edits."""
from contextlib import contextmanager
import binaryninja as bn
from .core import Edit, ReviewError


def required(params, *keys):
    for key in keys:
        value = params.get(key)
        if value is not None and value != "":
            return value
    raise ReviewError("Missing parameter: " + "/".join(keys))


def text(value, allow_empty=False):
    if not isinstance(value, str) or "\x00" in value:
        raise ReviewError("Expected text without NUL bytes.")
    if not allow_empty and not value.strip():
        raise ReviewError("Text must not be empty.")
    return value


def type_text(view, typ, name=""):
    if typ is None:
        return "<undefined>"
    lines = typ.get_lines(view, name, collapsed=False)
    return "\n".join("".join(token.text for token in line.tokens) for line in lines) or str(typ)


def type_state(view, name):
    """One named definition, including its identity and user/automatic ownership."""
    typ = view.get_type_by_name(name)
    if typ is None:
        return None
    return (view.get_type_id(name), type_text(view, typ, name), bool(view.is_type_auto_defined(name)))


def type_dependencies(view, roots):
    """Snapshot only named types reachable from proposed immutable types.

    Follow named references, child types, and inherited bases transitively. Keep
    unresolved references too, so a later definition cannot silently change the
    meaning of a proposal. Retain visited objects to avoid Python ID reuse.
    """
    pending, visited, named = list(roots), {}, {}
    while pending:
        typ = pending.pop()
        if typ is None or id(typ) in visited:
            continue
        visited[id(typ)] = typ
        references = []
        registered = typ.registered_name
        if registered is not None:
            references.append(registered)
        if typ.type_class == bn.TypeClass.NamedTypeReferenceClass:
            references.append(typ)
        for reference in references:
            name = str(reference.name)
            if name not in named:
                named[name] = type_state(view, name)
                pending.append(view.get_type_by_name(name))
        pending.extend(typ.children)
        if typ.type_class == bn.TypeClass.StructureTypeClass:
            pending.extend(base.type for base in typ.base_structures)
        elif typ.type_class == bn.TypeClass.FragmentTypeClass:
            pending.append(typ.target)
    return tuple(sorted(named.items()))


def protect_type_dependencies(view, edit, roots):
    roots = tuple(roots)
    reader = edit.read
    edit.expected = (edit.expected, type_dependencies(view, roots))
    edit.read = lambda: (reader(), type_dependencies(view, roots))
    return edit


def bind_function(view, func):
    """Bind to the original address, platform, and architecture across renames."""
    addr, platform, architecture = func.start, func.platform, func.arch.name
    def resolve():
        # get_function_at's second parameter is a Platform, not an Architecture.
        result = view.get_function_at(addr, plat=platform)
        if result is None or result.arch.name != architecture or result.platform != platform:
            raise ReviewError("Target function no longer exists on its original platform and architecture.")
        return result
    return func, resolve


class Backend:
    def __init__(self, view):
        self.view = view

    @contextmanager
    def transaction(self):
        # Unlike an apply-then-undo preview, this runs only after Accept.
        undo_id = self.view.file.begin_undo_actions(False)
        try:
            yield
            self.view.file.commit_undo_actions(undo_id)
        except BaseException:
            self.view.file.revert_undo_actions(undo_id)
            raise
        try:
            self.view.update_analysis()
        except Exception as error:
            # Commit already succeeded. An analysis scheduling error must not
            # misreport the accepted change as an unapplied failed proposal.
            bn.log_warn(f"AI Review: edit committed; analysis update failed: {error}")

    def function(self, identifier):
        try:
            addr = self.view.parse_expression(text(identifier))
        except (ValueError, TypeError):
            matches = [f for f in self.view.functions
                       if f.name == identifier or (f.symbol and f.symbol.raw_name == identifier)]
        else:
            matches = self.view.get_functions_at(addr)
        if len(matches) != 1:
            raise ReviewError(f"Function must resolve unambiguously: {identifier!r}")
        return bind_function(self.view, matches[0])

    def function_edit(self, identifier, kind, value):
        func, resolve = self.function(identifier)
        key = (kind, func.start, func.arch.name)
        if kind == "function_name":
            value = text(value)
            read = lambda: resolve().name
            def write():
                resolve().name = value
        elif kind == "function_comment":
            value = text(value, allow_empty=True)
            read = lambda: resolve().comment or ""
            def write():
                resolve().comment = value
        elif kind == "function_type":
            typ, _ = self.view.parse_type_string(text(value), import_dependencies=False)
            if typ.type_class != bn.TypeClass.FunctionTypeClass:
                raise ReviewError("Expected a function prototype.")
            value = type_text(self.view, typ)
            read = lambda: type_text(self.view, resolve().type)
            def write():
                resolve().set_user_type(typ)
        else:
            raise ReviewError("Unsupported function edit.")
        before = read()
        edit = Edit(kind, key, f"{kind.replace('_', ' ').title()} · {func.start:#x}",
                    before, value, before, read, write, func.start)
        return protect_type_dependencies(self.view, edit, (typ,)) if kind == "function_type" else edit

    def comment(self, addr, value):
        if not self.view.is_valid_offset(addr):
            raise ReviewError("Comment address is not mapped.")
        value = text(value, allow_empty=True)
        read = lambda: self.view.get_comment_at(addr) or ""
        before = read()
        return Edit("comment", ("comment", addr), f"Address comment · {addr:#x}",
                    before, value, before, read,
                    lambda: self.view.set_comment_at(addr, value), addr)

    def variable(self, identifier, var_name, kind, value, parsed_type=None):
        func, resolve_function = self.function(identifier)
        matches = [v for v in func.vars if v.name == var_name]
        if len(matches) != 1:
            raise ReviewError(f"Variable must resolve unambiguously: {var_name!r}")
        var_id = matches[0].identifier
        def resolve():
            items = [v for v in resolve_function().vars if v.identifier == var_id]
            if len(items) != 1:
                raise ReviewError("Target variable no longer exists.")
            return items[0]
        if kind == "variable_name":
            read = lambda: resolve().name
            value = text(value)
            def write():
                var = resolve()
                resolve_function().create_user_var(var, var.type, value)
        elif kind == "variable_type":
            read = lambda: type_text(self.view, resolve().type)
            if parsed_type is None:
                typ, _ = self.view.parse_type_string(text(value), import_dependencies=False)
            else:
                typ = parsed_type
            value = type_text(self.view, typ)
            def write():
                var = resolve()
                resolve_function().create_user_var(var, typ, var.name)
        else:
            raise ReviewError("Unsupported variable edit.")
        before = read()
        # Check only the field being changed. Both writes resolve the variable
        # again and preserve the latest value of the other field at acceptance.
        edit = Edit(kind, ("variable", func.start, func.arch.name, var_id),
                    f"{kind.replace('_', ' ').title()} · {func.start:#x} · {var_name}",
                    before, value, before, read, write, func.start)
        return protect_type_dependencies(self.view, edit, (typ,)) if kind == "variable_type" else edit
