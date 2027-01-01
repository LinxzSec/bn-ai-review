"""Small, visible lifecycle messages without changing Binary Ninja log settings."""
import binaryninja as bn

VERSION = "0.2.6"


def announce(message, level="info"):
    text = "[AI Review] " + message
    print(text, flush=True)
    logger = bn.log_warn if level == "warning" else bn.log_info
    logger(message, logger="AI Review")


def startup():
    announce(f"v{VERSION} enabled. Sidebar and inline decompiler review are ready. Review proxy is stopped; start it before connecting agents.")


def probe_inline(view, address):
    """Exercise the registered layer through a real core cursor, without edits.

    This checks native render dispatch and serialization separately from the
    visible pane's layer settings, refresh, and mouse hit testing.
    """
    from .core import ReviewError
    from .inline import action_identity
    functions = view.get_functions_containing(address)
    if len(functions) != 1:
        raise ReviewError("Select an address contained in exactly one analyzed function.")
    function = functions[0]
    from .render import ReviewRenderLayer, is_review_line
    layer = bn.RenderLayer[ReviewRenderLayer.name]
    root = bn.LinearViewObject.single_function_language_representation(function, language="Pseudo C")
    cursor = bn.LinearViewCursor(root)
    cursor.add_render_layer(layer)
    cursor.seek_to_begin()
    objects, rows, actions = [], 0, []
    for _ in range(256):
        if not cursor.valid:
            break
        obj = cursor.current_object
        if obj is not None and obj.identifier.name not in objects:
            objects.append(obj.identifier.name)
        for line in cursor.lines:
            rows += int(is_review_line(line.contents))
            for token in line.contents.tokens:
                identity = action_identity(token, bn.InstructionTextTokenType.AnnotationToken)
                if identity is not None:
                    actions.append(identity)
        if not cursor.next():
            break
    else:
        raise ReviewError("Inline core probe exceeded its cursor traversal limit.")
    return {"function": hex(function.start), "objects": objects, "review_rows": rows,
            "legacy_actions": actions, "controls": "Qt code-pane review card", "database_writes": 0}
