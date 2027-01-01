"""Pure placement and bounded text previews for decompiler review annotations."""
from dataclasses import dataclass
import re


ACTION_MARKER = "bn_ai_review.action.v1"
ROW_MARKER = "bn_ai_review.row.v1"
ACTION_LABELS = {"accept": "[Accept]", "reject": "[Reject]"}


@dataclass(frozen=True)
class LineAnchor:
    address: int
    variable_ids: tuple = ()


def placements(proposals, anchors, function_start, architecture, *, entry_only=False):
    """Place each atomic proposal once per function, next to its first target.

    A missing/optimized-away variable gets a function-level annotation. Address
    edits whose instructions are not rendered stay available in the sidebar.
    """
    output = {}
    if not anchors:
        return output
    variables, addresses = {}, {}
    for index, line in enumerate(anchors):
        addresses.setdefault(line.address, index)
        for identifier in line.variable_ids:
            variables.setdefault(identifier, index)
    for proposal in proposals:
        candidates = []
        for edit in proposal.edits:
            target = edit.target
            if target[0] == "variable":
                if target[1:3] == (function_start, architecture):
                    if entry_only:
                        if function_start in addresses:
                            candidates.append(addresses[function_start])
                    else:
                        candidates.append(variables.get(target[3], 0))
            elif edit.kind in ("function_name", "function_comment", "function_type"):
                if target[1:3] == (function_start, architecture):
                    if not entry_only:
                        candidates.append(0)
                    elif function_start in addresses:
                        candidates.append(addresses[function_start])
            elif edit.address is not None:
                if edit.address == function_start:
                    if not entry_only:
                        candidates.append(0)
                    elif function_start in addresses:
                        candidates.append(addresses[function_start])
                elif edit.address in addresses:
                    candidates.append(addresses[edit.address])
        if candidates:
            output.setdefault(min(candidates), []).append(proposal)
    return output


def pane_proposals(proposals, function_start, architecture, ranges, address):
    """Select proposals for a code pane independently of its current IL level."""
    output = []
    for proposal in proposals:
        for edit in proposal.edits:
            target = edit.target
            if target[0] == "type":
                # Type definitions affect the whole selected BinaryView.
                output.append(proposal)
                break
            if target[0] == "variable" or edit.kind in ("function_name", "function_comment", "function_type"):
                if target[1:3] == (function_start, architecture):
                    output.append(proposal)
                    break
            elif edit.address is not None and (edit.address == address or
                    any(start <= edit.address < end for start, end in ranges)):
                output.append(proposal)
                break
    return tuple(output)


def compact(text, limit=110):
    # Keep control characters and multiline agent text out of action rows.
    text = " ".join(text.split())
    text = "".join(c if c.isprintable() else "?" for c in text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def preview_rows(proposal):
    """Return (role, text) rows. The sidebar always retains the complete diff."""
    rows = [("header", f"AI review {proposal.id[:8]} · {proposal.status} · " + compact(proposal.edits[0].title))]
    for edit in proposal.edits[:3]:
        if len(proposal.edits) > 1:
            rows.append(("detail", compact(edit.title)))
        rows.extend((role, prefix + compact(value or "<empty>"))
                    for role, prefix, value in (("before", "− ", edit.before), ("after", "+ ", edit.after)))
    if len(proposal.edits) > 3:
        rows.append(("detail", f"{len(proposal.edits) - 3} more edits; full diff in AI Review sidebar"))
    if len(proposal.edits) > 1:
        rows.append(("detail", f"Accept/Reject covers all {len(proposal.edits)} edits in this proposal"))
    if proposal.error:
        rows.append(("error", compact(proposal.error)))
    return rows


def action_identity(token, annotation_type):
    """Only our tagged action tokens can invoke a decision, never plain text."""
    names = getattr(token, "typeNames", ())
    if token.type != annotation_type or len(names) != 2 or names[0] != ACTION_MARKER:
        return None
    proposal_id = names[1]
    if not isinstance(proposal_id, str) or not re.fullmatch(r"[0-9a-f]{32}", proposal_id):
        return None
    if token.value != int(proposal_id[:16], 16):
        return None
    for action, label in ACTION_LABELS.items():
        if token.text == label:
            return proposal_id, action
    return None
