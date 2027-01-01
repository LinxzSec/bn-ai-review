"""Read-only review previews across native disassembly and IL surfaces."""
import binaryninja as bn
from .inline import ROW_MARKER, LineAnchor, placements, preview_rows, action_identity
from .runtime import runtime


def anchor(line):
    return LineAnchor(line.address, tuple(token.value for token in line.tokens
        if token.type == bn.InstructionTextTokenType.LocalVariableToken
        or token.context == bn.InstructionTextTokenContext.LocalVariableTokenContext))


def is_review_line(line):
    return any(token.typeNames and token.typeNames[0] == ROW_MARKER for token in line.tokens)


COLORS = {"header": bn.HighlightStandardColor.BlueHighlightColor,
          "before": bn.HighlightStandardColor.RedHighlightColor,
          "after": bn.HighlightStandardColor.GreenHighlightColor,
          "error": bn.HighlightStandardColor.YellowHighlightColor}


def annotation_lines(proposal, reference):
    address = reference.address or 0
    result = []
    for role, text in preview_rows(proposal):
        tokens = [bn.InstructionTextToken(bn.InstructionTextTokenType.CommentToken, "    // " + text,
                    typeNames=[ROW_MARKER, proposal.id])]
        # Synthetic rows carry no IL instruction: they are presentation, not code.
        result.append(bn.DisassemblyTextLine(tokens, address=address, color=COLORS.get(role)))
    return result


class ReviewRenderLayer(bn.RenderLayer):
    name = "AI Review Inline"
    # Existing/saved view settings may omit an enabled-by-default layer.
    default_enable_state = bn.RenderLayerDefaultEnableState.AlwaysEnabledRenderLayerDefaultEnableState

    def apply_to_linear_view_object(self, obj, prev, next, lines):
        name = obj.identifier.name
        runtime.record_render("linear objects", detail=name)
        if name in {"HLIL Function Body", "HLIL SSA Function Body", "Language Representation Function Body"}:
            # The native base dispatch uses lines[0].function. Leading blank or
            # decorative lines need not have one, so use the first owned line.
            function = None
            for line in lines:
                if line.function is not None:
                    function = line.function
                    break
            return self.apply_to_high_level_il_body(function, lines)
        # LLIL/MLIL/disassembly objects may render one block at a time. Put
        # function and variable previews at the entry, not once in every block.
        if any(line.function is not None and line.type == bn.LinearDisassemblyLineType.CodeDisassemblyLineType for line in lines):
            for line in lines:
                if line.function is not None:
                    function = line.function
                    break
            return self.apply_to_body(function, lines, entry_only=True)
        return super().apply_to_linear_view_object(obj, prev, next, lines)

    def apply_to_high_level_il_body(self, function, lines):
        return self.apply_to_body(function, lines)

    def apply_to_body(self, function, lines, *, entry_only=False):
        if any(is_review_line(line.contents) for line in lines):
            lines = [line for line in lines if not is_review_line(line.contents)]
        if function is None:
            runtime.record_render("linear bodies", detail="no function")
            return lines
        pending = runtime.previews(function.view)
        layout = placements(pending, [anchor(line.contents) for line in lines], function.start, function.arch.name,
                            entry_only=entry_only)
        runtime.record_render("linear bodies", function, len(pending), sum(map(len, layout.values())))
        if not layout:
            return lines
        result = []
        for index, line in enumerate(lines):
            for proposal in layout.get(index, ()):
                for contents in annotation_lines(proposal, line.contents):
                    # Use ordinary text rows inside the body. NoteLineType is
                    # intended for function-note sections with different UI rules.
                    result.append(bn.LinearDisassemblyLine(bn.LinearDisassemblyLineType.CodeDisassemblyLineType,
                        function, line.block, contents, line.view))
            result.append(line)
        return result

    def apply_to_flow_graph(self, graph):
        function = graph.function
        if function is None:
            runtime.record_render("graphs", detail="no function")
            return
        # Handle all IL/disassembly nodes together, so repeated uses and batches get
        # exactly one review annotation rather than one copy per basic block.
        nodes = []
        for node in graph.nodes:
            lines = node.lines
            if any(is_review_line(line) for line in lines):
                lines = [line for line in lines if not is_review_line(line)]
                node.lines = lines
            nodes.append((node, lines))
        flat = [line for _, lines in nodes for line in lines]
        pending = runtime.previews(function.view)
        layout = placements(pending, [anchor(line) for line in flat],
                            function.start, function.arch.name)
        runtime.record_render("graphs", function, len(pending), sum(map(len, layout.values())),
                              detail=f"{len(nodes)} code nodes")
        if not layout:
            return
        offset = 0
        for node, lines in nodes:
            result = []
            for index, line in enumerate(lines):
                for proposal in layout.get(offset + index, ()):
                    result.extend(annotation_lines(proposal, line))
                result.append(line)
            node.lines = result
            offset += len(lines)


def handle_double_click(view, token_state):
    identity = action_identity(token_state.token, bn.InstructionTextTokenType.AnnotationToken)
    if identity is None:
        return False
    proposal_id, action = identity
    # Compatibility with old rows still visible during a refresh. A stale token is consumed
    # without invoking Binary Ninja's default token navigation/rename behavior.
    runtime.decide_inline(view.getData(), proposal_id, action)
    return True


def register():
    ReviewRenderLayer.register()
