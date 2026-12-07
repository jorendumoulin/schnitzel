"""Recognise the vector unit's datapath operations from a linalg body.

The AluAccelerator is fixed-function: which operation it performs is a CSR value, not
something the access pattern encodes. So the compiler has to decide, for a given
elementwise body, whether the datapath implements it -- and if so, with which selector and
which fixed-point shift.

Matching the *body* rather than trusting an attribute is deliberate. The body is the
specification: it says exactly what the operation computes, in the same integer arithmetic
the hardware uses. A body the datapath cannot implement then falls through to RISC-V on its
own, which is the right answer, and no annotation can claim a lowering the hardware does
not have. It also survives the round trip through MLIR text, which a discardable attribute
on ``linalg.generic`` does not -- xdsl's custom parser drops those.

The selectors mirror ``AluOp`` in ``src/main/scala/datapath/Alu.scala``; the two must agree
or the hardware quietly computes something else.
"""

from dataclasses import dataclass

from xdsl.dialects import arith
from xdsl.dialects.builtin import IntegerAttr
from xdsl.dialects.linalg.ops import YieldOp as LinalgYieldOp
from xdsl.ir import Block, Operation, SSAValue

# AluOp encodings, mirroring datapath/Alu.scala.
ADD = 0
SUB = 1
MUL = 2
XOR = 3
SILU = 4
MUL_SHIFT = 5
SHIFT_ROUND = 6
REQUANT_I8 = 7

# The hard-swish constants, mirroring the same file. y = x * clamp(x+3, 0, 6) / 6, with the
# divide as a reciprocal multiply so the datapath needs no divider.
SILU_INV6 = (1 << 16) // 6
SILU_RECIP_SHIFT = 16
SILU_KNEE = 3


@dataclass(frozen=True)
class AluOperation:
    """A datapath operation the hardware can perform, and its configuration."""

    select: int
    shift: int
    unary: bool


def _const(value: SSAValue) -> int | None:
    """The integer a value is, if it is a constant."""
    op = value.owner
    if isinstance(op, arith.ConstantOp):
        attr = op.value
        data = getattr(attr, "value", None)
        if data is not None and hasattr(data, "data"):
            return int(data.data)
    return None


def _producer(value: SSAValue) -> Operation | None:
    """The op that defines a value, or None for a block argument."""
    owner = value.owner
    return owner if isinstance(owner, Operation) else None


def _yielded(block: Block) -> Operation | None:
    term = block.last_op
    if not isinstance(term, LinalgYieldOp) or len(term.operands) != 1:
        return None
    return _producer(term.operands[0])


def match_body(block: Block) -> AluOperation | None:
    """Classify an elementwise linalg body, or return None if the datapath cannot do it.

    ``block`` has the operand element types as arguments: ``(a, b, out)`` for a binary op
    and ``(a, out)`` for a unary one.
    """
    result = _yielded(block)
    if result is None:
        return None

    args = block.args
    n_in = len(args) - 1
    a = args[0] if n_in >= 1 else None
    b = args[1] if n_in >= 2 else None

    def is_arg(value: SSAValue, arg: SSAValue | None) -> bool:
        return arg is not None and value is arg

    # (a * b) >> shift -- the gate multiply, which rescales as it multiplies.
    if isinstance(result, arith.ShRSIOp):
        shift = _const(result.operands[1])
        inner = result.operands[0].owner
        if shift is not None and isinstance(inner, arith.MuliOp):
            x, y = inner.operands
            if (is_arg(x, a) and is_arg(y, b)) or (is_arg(x, b) and is_arg(y, a)):
                return AluOperation(MUL_SHIFT, shift, unary=False)

    # sat8((a + half) >> shift) -- the requantise that feeds the down projection an INT8
    # operand. Matched as clamp(shift_round(a)), innermost first.
    requant = _match_requant(result, a)
    if requant is not None:
        return requant

    # silu(a): the hard-swish the datapath implements. Every constant in the body is
    # cross-checked against the hardware's, so a body that computes a *similar* activation
    # is rejected rather than silently lowered to a different function.
    silu = _match_silu(result, a)
    if silu is not None:
        return silu

    # Plain elementwise arithmetic, no rescale.
    binary = {arith.AddiOp: ADD, arith.SubiOp: SUB, arith.MuliOp: MUL, arith.XOrIOp: XOR}
    for cls, select in binary.items():
        if isinstance(result, cls):
            x, y = result.operands
            if (is_arg(x, a) and is_arg(y, b)) or (select in (ADD, MUL, XOR) and is_arg(x, b) and is_arg(y, a)):
                return AluOperation(select, 0, unary=False)

    return None


# The dispatch pass reads the body and records what it found; by the time the accfg
# lowering runs, the body is gone (the dart pipeline drops it, because an accelerator is
# fixed-function and its template already says what it computes). These attributes carry
# the decision across that gap. They are set programmatically and never parsed from text --
# xdsl's custom parser for `linalg.generic` drops unknown attributes, so a selector written
# into a .mlir file would silently vanish.
ALU_OP_ATTR = "alu_op"
ALU_SHIFT_ATTR = "alu_shift"
ALU_ATTRS = (ALU_OP_ATTR, ALU_SHIFT_ATTR)


def record(op: Operation, matched: AluOperation) -> None:
    """Stamp a matched datapath operation onto the op that will be lowered."""
    op.attributes[ALU_OP_ATTR] = IntegerAttr(matched.select, 32)
    op.attributes[ALU_SHIFT_ATTR] = IntegerAttr(matched.shift, 32)


def carry(src: Operation, dst: Operation) -> Operation:
    """Copy the recorded selector onto a rewritten op, so it survives the dart pipeline."""
    for key in ALU_ATTRS:
        if key in src.attributes:
            dst.attributes[key] = src.attributes[key]
    return dst


def recorded(op: Operation) -> AluOperation | None:
    """The datapath operation stamped on this op, if any."""
    if ALU_OP_ATTR not in op.attributes:
        return None
    select_attr = op.attributes[ALU_OP_ATTR]
    assert isinstance(select_attr, IntegerAttr), f"{ALU_OP_ATTR} must be an integer"
    select = select_attr.value.data
    shift_attr = op.attributes.get(ALU_SHIFT_ATTR)
    shift = shift_attr.value.data if isinstance(shift_attr, IntegerAttr) else 0
    return AluOperation(select, shift, unary=select in (SILU, SHIFT_ROUND, REQUANT_I8))


def _clamp_bounds(result: Operation) -> tuple[Operation, int, int] | None:
    """Peel a `min(max(x, lo), hi)` (in either nesting order) off the result."""
    if isinstance(result, arith.MinSIOp):
        hi = _const(result.operands[1])
        inner = result.operands[0].owner
        if hi is not None and isinstance(inner, arith.MaxSIOp):
            lo = _const(inner.operands[1])
            if lo is not None and (x := _producer(inner.operands[0])) is not None:
                return x, lo, hi
    if isinstance(result, arith.MaxSIOp):
        lo = _const(result.operands[1])
        inner = result.operands[0].owner
        if lo is not None and isinstance(inner, arith.MinSIOp):
            hi = _const(inner.operands[1])
            if hi is not None and (x := _producer(inner.operands[0])) is not None:
                return x, lo, hi
    return None


def _match_requant(result: Operation, a: SSAValue | None) -> AluOperation | None:
    """sat8(round(a >> shift)) -- op 7.

    Accepts a trailing truncation. Saturating to the INT8 range and then narrowing to i8 is
    how the operation is written when the result really is an INT8 tensor, and the datapath
    does both: it packs the low byte of every lane. Without this the trunc would fall to the
    scalar core, which cannot address a tiled layout -- and that pins the buffer flat while
    the tensor array reading it wants it tiled.
    """
    if isinstance(result, arith.TruncIOp):
        narrowed = _producer(result.operands[0])
        if narrowed is None:
            return None
        result = narrowed
    clamped = _clamp_bounds(result)
    if clamped is None:
        return None
    inner, lo, hi = clamped
    if (lo, hi) != (-128, 127):
        return None
    if not isinstance(inner, arith.ShRSIOp):
        return None
    shift = _const(inner.operands[1])
    if shift is None:
        return None
    # shift == 0 adds no rounding term, so the addend is absent entirely.
    if shift == 0:
        return AluOperation(REQUANT_I8, 0, unary=True) if _is(inner.operands[0], a) else None
    rounded = inner.operands[0].owner
    if not isinstance(rounded, arith.AddiOp):
        return None
    half = _const(rounded.operands[1])
    if half != (1 << (shift - 1)):
        return None
    return AluOperation(REQUANT_I8, shift, unary=True) if _is(rounded.operands[0], a) else None


def _is(value: SSAValue, arg: SSAValue | None) -> bool:
    return arg is not None and value is arg


def _match_silu(result: Operation, a: SSAValue | None) -> AluOperation | None:
    """x * clamp(x + 3, 0, 6) / 6 in fixed point -- op 4.

    The shift is recovered from the knee constant and then every other constant is checked
    against it. That is the point of matching the body at all: an activation that merely
    looks like this one must not be lowered to this one.
    """
    # y = (siluProd * INV6) >> RECIP_SHIFT
    if not isinstance(result, arith.ShRSIOp):
        return None
    if _const(result.operands[1]) != SILU_RECIP_SHIFT:
        return None
    recip = result.operands[0].owner
    if not isinstance(recip, arith.MuliOp) or _const(recip.operands[1]) != SILU_INV6:
        return None

    # siluProd = (a * gate) >> shift
    prod_shift = recip.operands[0].owner
    if not isinstance(prod_shift, arith.ShRSIOp):
        return None
    shift = _const(prod_shift.operands[1])
    if shift is None:
        return None
    prod = prod_shift.operands[0].owner
    if not isinstance(prod, arith.MuliOp):
        return None

    # gate = clamp(a + 3<<shift, 0, 6<<shift), and the other multiplicand is a itself.
    x, y = prod.operands
    gate_owner = _producer(y) if _is(x, a) else (_producer(x) if _is(y, a) else None)
    if gate_owner is None:
        return None
    clamped = _clamp_bounds(gate_owner)
    if clamped is None:
        return None
    inner, lo, hi = clamped
    one = 1 << shift
    if lo != 0 or hi != 6 * one:
        return None
    if not isinstance(inner, arith.AddiOp) or _const(inner.operands[1]) != SILU_KNEE * one:
        return None
    return AluOperation(SILU, shift, unary=True) if _is(inner.operands[0], a) else None
