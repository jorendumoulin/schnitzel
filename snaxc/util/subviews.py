from typing import cast

from xdsl.dialects import arith, builtin, memref
from xdsl.dialects.builtin import FixedBitwidthType, MemRefType
from xdsl.ir import Attribute, Operation, OpResult, SSAValue
from xdsl.utils.hints import isa

DYNAMIC = builtin.DYNAMIC_INDEX


def element_strides(t: Attribute) -> list[int] | None:
    """Strides of `t` in elements, or None if they are not statically computable.

    A tiled layout is not a stride vector at all -- an index maps through the tiling before
    it reaches an address -- so callers get None and leave that arithmetic to
    `convert-memref-to-arith`, which knows the tiling.
    """
    if not isa(t, MemRefType[Attribute]):
        return None
    if not isinstance(t.get_element_type(), FixedBitwidthType):
        return None
    strides = t.get_strides()
    if strides is None:
        return None
    resolved = [stride for stride in strides if stride is not None]
    return resolved if len(resolved) == len(strides) else None


def byte_strides(t: Attribute) -> list[int] | None:
    """`element_strides` scaled to bytes -- what address arithmetic needs."""
    strides = element_strides(t)
    if strides is None:
        return None
    size = cast(FixedBitwidthType, cast(MemRefType[Attribute], t).get_element_type()).size
    return [stride * size for stride in strides]


def base_pointer(value: SSAValue, ops: list[Operation]) -> SSAValue:
    """Aligned pointer of `value`, shifted past the offsets of any enclosing subviews."""
    shift: list[SSAValue] = []
    constant = 0
    source = value
    while isinstance(source, OpResult) and isinstance(view := source.op, memref.SubviewOp):
        scales = byte_strides(view.source.type)
        if scales is None:
            break
        dynamic = iter(view.offsets)
        for scale, static in zip(scales, view.static_offsets.get_values()):
            if static != DYNAMIC:
                constant += static * scale
                continue
            offset = next(dynamic)
            if scale != 1:
                factor = arith.ConstantOp.from_int_and_width(scale, builtin.IndexType())
                scaled = arith.MuliOp(offset, factor)
                ops.extend((factor, scaled))
                offset = scaled.result
            shift.append(offset)
        source = view.source

    extract = memref.ExtractAlignedPointerAsIndexOp.get(source)
    ops.append(extract)
    pointer: SSAValue = extract.aligned_pointer
    if constant:
        const = arith.ConstantOp.from_int_and_width(constant, builtin.IndexType())
        add = arith.AddiOp(pointer, const)
        ops.extend((const, add))
        pointer = add.result
    for offset in shift:
        add = arith.AddiOp(pointer, offset)
        ops.append(add)
        pointer = add.result
    return pointer
