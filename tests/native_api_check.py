"""License-free API/ABI check; run with the installed Binary Ninja on PYTHONPATH.

No database is opened. Function/view ownership and writes are test doubles;
Platform/Architecture pointers, type objects, variable IDs, tokens, and line
serialization use the installed SDK. Run this separately from the unit suite.
"""
from contextlib import contextmanager
import ctypes
import inspect
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import binaryninja as bn
from binaryninja import _binaryninjacore as core
from bn_ai_review import backend
from bn_ai_review.core import ReviewQueue
from bn_ai_review.native import NativeBackend

arch = SimpleNamespace(name="aarch64", handle=ctypes.pointer(core.BNArchitecture()))
platform = SimpleNamespace(name="test-aarch64", handle=ctypes.pointer(core.BNPlatform()))
data = SimpleNamespace(handle=ctypes.pointer(core.BNBinaryView()))
var_id = bn.CoreVariable(bn.VariableSourceType.RegisterVariableSourceType, 296, 1).identifier
var = SimpleNamespace(identifier=var_id, name="result_1", type=bn.Type.int(4))
function = SimpleNamespace(start=0x401000, arch=arch, platform=platform, view=data,
                           handle=ctypes.pointer(core.BNFunction()), vars=[var])
writes = []
def create(variable, typ, name):
    variable.type, variable.name = typ, name
    writes.append(name)
function.create_user_var = create
signature = inspect.signature(bn.BinaryView.get_function_at)
platform_abi = core._BNGetAnalysisFunction.argtypes[1]
def lookup(addr, plat=None):
    signature.bind(data, addr, plat=plat)
    # Use the actual native ABI conversion without calling core on fake handles.
    platform_abi.from_param(plat.handle)
    return function if addr == function.start and plat is platform else None
data.parse_expression = lambda value: int(value, 16)
data.get_functions_at = lambda addr: [function] if addr == function.start else []
data.get_function_at = lookup
try:
    lookup(function.start, arch)
except TypeError as error:
    assert "LP_BNPlatform" in str(error) and "LP_BNArchitecture" in str(error)
else:
    raise AssertionError("Installed ABI unexpectedly accepted an Architecture as a Platform")

@contextmanager
def transaction():
    yield

queue = ReviewQueue(transaction)
adapter = NativeBackend(data)
rename = queue.stage(adapter.request_native("bn_variable_rename", {
    "function": "0x401000", "variable": "result_1", "newName": "mcp_result_1"}))
assert writes == [] and var.name == "result_1"
backend.type_text = lambda view, typ, name="": str(typ)
data.parse_type_string = lambda *args, **kwargs: (bn.Type.int(8), "")
typ = queue.stage(adapter.request_native("bn_variable_set_type", {
    "function": "0x401000", "variable": "result_1", "definition": "int64_t"}))

rt = ModuleType("bn_ai_review.runtime")
rt.runtime = SimpleNamespace(previews=lambda _: queue.previews(), record_render=lambda *args, **kwargs: None,
    decide_inline=lambda view, pid, action: queue.accept(pid) if action == "accept" else queue.reject(pid))
sys.modules[rt.__name__] = rt
from bn_ai_review.render import ReviewRenderLayer, is_review_line
layer = ReviewRenderLayer()
assert layer.default_enable_state == bn.RenderLayerDefaultEnableState.AlwaysEnabledRenderLayerDefaultEnableState
token = bn.InstructionTextToken(bn.InstructionTextTokenType.LocalVariableToken, "result_1", value=var_id)
original = [bn.LinearDisassemblyLine(bn.LinearDisassemblyLineType.CodeDisassemblyLineType, function, None,
             bn.DisassemblyTextLine([token], address=function.start), data)]
obj = SimpleNamespace(identifier=SimpleNamespace(name="Language Representation Function Body"))
rendered = layer.apply_to_linear_view_object(obj, None, None, original)
assert len(rendered) > len(original) and writes == []
review_rows = 0
for line in rendered:
    # Serialize the full native line, including ownership and action metadata.
    native = line._to_core_struct()
    assert bool(native.function) and bool(native.view)
    tokens = bn.InstructionTextToken._from_core_struct(native.contents.tokens, native.contents.count)
    assert not any(t.type == bn.InstructionTextTokenType.AnnotationToken for t in tokens)
    review_rows += int(is_review_line(line.contents))
assert review_rows == 6
assert queue.accept(rename.id).status == "accepted"
assert queue.accept(rename.id).status == "accepted"
assert var.name == "mcp_result_1" and len(writes) == 1
assert queue.accept(typ.id).status == "accepted"
assert var.name == "mcp_result_1" and var.type.width == 8 and len(writes) == 2
assert layer.apply_to_linear_view_object(obj, None, None, rendered) == original
print("Installed SDK checks passed: real Platform ABI, variable IDs, immutable types, Linear dispatch, full preview-line serialization, and independent name/type acceptance. Qt buttons are checked separately. No database opened or changed.")
