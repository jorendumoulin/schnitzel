"""The vector unit's compiler contract: which bodies it claims, and how it is configured.

The AluAccelerator is fixed-function, so two things have to be right that no shape check
catches. Its CSR map has to match the RTL register for register -- a mismatch configures
the right values into the wrong registers and the hardware computes something else. And
the body matcher has to recognise exactly the arithmetic the datapath implements -- a body
that merely *resembles* one of its operations must be rejected, not lowered to it.
"""

from typing import Any

import pytest
from xdsl.context import Context
from xdsl.dialects import arith, func, linalg, tensor
from xdsl.dialects import test as test_dialect
from xdsl.dialects.builtin import Builtin, i32
from xdsl.dialects.linalg.ops import GenericOp
from xdsl.parser import Parser

from snaxc.hw.accelerators.alu import Alu
from snaxc.hw.accelerators.alu_ops import MUL, MUL_SHIFT, REQUANT_I8, SILU, AluOperation, match_body, record

SHIFT = 5
ONE = 1 << SHIFT


def _params(lanes: int = 8) -> dict[str, Any]:
    streamer = {"access_width": 64, "temporal_dims": 2, "spatial_dims": [4]}
    return {
        "lanes": lanes,
        "elem_bits": 32,
        "ops": "add,sub,mul,xor,silu,mulShift,shiftRound,requantI8",
        "a": dict(streamer),
        "b": dict(streamer),
        "c": dict(streamer),
    }


def _match(body: str, unary: bool) -> AluOperation | None:
    ctx = Context(allow_unregistered=True)
    for d in (Builtin, linalg.Linalg, arith.Arith, func.Func, tensor.Tensor):
        ctx.load_dialect(d)
    idm = "affine_map<(d0, d1) -> (d0, d1)>"
    t = "tensor<8x32xi32>"
    args, ins, bargs, maps = (
        (f"%a : {t}", f"%a : {t}", "%x : i32, %z : i32", f"{idm}, {idm}")
        if unary
        else (f"%a : {t}, %b : {t}", f"%a, %b : {t}, {t}", "%x : i32, %w : i32, %z : i32", f"{idm}, {idm}, {idm}")
    )
    src = (
        f"builtin.module {{\n  func.func @f({args}) -> {t} {{\n"
        f"    %o = tensor.empty() : {t}\n"
        f"    %r = linalg.generic {{indexing_maps = [{maps}], "
        f'iterator_types = ["parallel", "parallel"]}} ins({ins}) outs(%o : {t}) {{\n'
        f"    ^bb0({bargs}):\n{body}\n      linalg.yield %y : i32\n    }} -> {t}\n"
        f"    func.return %r : {t}\n  }}\n}}\n"
    )
    module = Parser(ctx, src).parse_module()
    for op in module.walk():
        if isinstance(op, GenericOp):
            return match_body(op.body.block)
    raise AssertionError("no linalg.generic parsed")


# --- the CSR contract with the RTL ---------------------------------------------------


def test_csr_map_matches_the_rtl():
    """These addresses are duplicated in tests/operators/swiglu/swiglu.cpp and in
    AluAccelerator.scala's CsrVals bundle. All three must agree."""
    pv = Alu.from_params(_params()).param_values()
    assert pv["a_addr"] == 0x900
    assert pv["b_addr"] == 0x906  # A is 6 registers: addr, 2 ts, 2 ub, 1 ss
    assert pv["c_addr"] == 0x90C
    # The scalar configuration sits between the streamers and the launch register.
    assert (pv["select"], pv["shift"], pv["mode"], pv["spatial_dim_mask"]) == (0x912, 0x913, 0x914, 0x915)
    # ...and the output width, which is what lets a requantise write packed INT8.
    assert pv["out_bytes"] == 0x916
    assert pv["start"] == 0x917 == Alu.from_params(_params()).barrier_address()


def test_unary_pass_keeps_the_output_on_the_c_streamer():
    """A unary op has two operands and the unit has three streamers. Zipping positionally
    would hand the output pattern to the B streamer and leave C unconfigured -- which the
    hardware reports as a stalled bypass buffer, not as an error."""
    alu = Alu.from_params(_params())
    assert alu.streamer_operand_order(3) == (0, 1, 2)  # binary: identity
    assert alu.streamer_operand_order(2) == (0, 0, 1)  # unary: B mirrors A, out on C


def test_template_is_one_dimensional():
    """No reduction and no second spatial axis: a wider template would let the scheduler
    find reuse the datapath cannot exploit."""
    alu = Alu.from_params(_params(lanes=8))

    op = test_dialect.TestOp(operands=test_dialect.TestOp(result_types=[i32] * 3).results)

    template = alu.get_template(op)
    assert [tuple(p.bounds) for p in template] == [(8,)] * 3


# --- the body matcher ----------------------------------------------------------------


@pytest.mark.parametrize(
    "body,unary,select,shift",
    [
        ("      %y = arith.muli %x, %w : i32", False, MUL, 0),
        (
            f"      %c = arith.constant {SHIFT} : i32\n"
            "      %m = arith.muli %x, %w : i32\n"
            "      %y = arith.shrsi %m, %c : i32",
            False,
            MUL_SHIFT,
            SHIFT,
        ),
        (
            f"      %h = arith.constant {1 << (SHIFT - 1)} : i32\n"
            "      %lo = arith.constant -128 : i32\n      %hi = arith.constant 127 : i32\n"
            f"      %c = arith.constant {SHIFT} : i32\n"
            "      %s0 = arith.addi %x, %h : i32\n      %s1 = arith.shrsi %s0, %c : i32\n"
            "      %s2 = arith.maxsi %s1, %lo : i32\n      %y = arith.minsi %s2, %hi : i32",
            True,
            REQUANT_I8,
            SHIFT,
        ),
        (
            f"      %three = arith.constant {3 * ONE} : i32\n      %zero = arith.constant 0 : i32\n"
            f"      %six = arith.constant {6 * ONE} : i32\n      %sh = arith.constant {SHIFT} : i32\n"
            "      %inv6 = arith.constant 10922 : i32\n      %rs = arith.constant 16 : i32\n"
            "      %g0 = arith.addi %x, %three : i32\n      %g1 = arith.maxsi %g0, %zero : i32\n"
            "      %gate = arith.minsi %g1, %six : i32\n      %p0 = arith.muli %x, %gate : i32\n"
            "      %p1 = arith.shrsi %p0, %sh : i32\n      %p2 = arith.muli %p1, %inv6 : i32\n"
            "      %y = arith.shrsi %p2, %rs : i32",
            True,
            SILU,
            SHIFT,
        ),
    ],
)
def test_matches_the_datapath_operations(body: str, unary: bool, select: int, shift: int):
    matched = _match(body, unary)
    assert matched is not None
    assert (matched.select, matched.shift) == (select, shift)


def test_rejects_an_activation_that_is_not_this_one():
    """The reciprocal constant is the hardware's `floor(2^16/6)`. A body dividing by
    something else is a different function and must fall through to RISC-V, not be
    silently lowered onto the datapath."""
    body = (
        f"      %three = arith.constant {3 * ONE} : i32\n      %zero = arith.constant 0 : i32\n"
        f"      %six = arith.constant {6 * ONE} : i32\n      %sh = arith.constant {SHIFT} : i32\n"
        "      %inv6 = arith.constant 8192 : i32\n      %rs = arith.constant 16 : i32\n"
        "      %g0 = arith.addi %x, %three : i32\n      %g1 = arith.maxsi %g0, %zero : i32\n"
        "      %gate = arith.minsi %g1, %six : i32\n      %p0 = arith.muli %x, %gate : i32\n"
        "      %p1 = arith.shrsi %p0, %sh : i32\n      %p2 = arith.muli %p1, %inv6 : i32\n"
        "      %y = arith.shrsi %p2, %rs : i32"
    )
    assert _match(body, unary=True) is None


def test_rejects_a_wrong_saturation_range():
    """Clamping to something other than the INT8 range is not requantI8."""
    body = (
        f"      %h = arith.constant {1 << (SHIFT - 1)} : i32\n"
        "      %lo = arith.constant -32768 : i32\n      %hi = arith.constant 32767 : i32\n"
        f"      %c = arith.constant {SHIFT} : i32\n"
        "      %s0 = arith.addi %x, %h : i32\n      %s1 = arith.shrsi %s0, %c : i32\n"
        "      %s2 = arith.maxsi %s1, %lo : i32\n      %y = arith.minsi %s2, %hi : i32"
    )
    assert _match(body, unary=True) is None


def test_rejects_a_reduction():
    """A body the datapath cannot do at all."""
    assert _match("      %y = arith.addi %x, %z : i32", False) is None


def test_requantise_packs_its_output():
    """A requantised operand is INT8 by construction. Packing it in the datapath is what
    removes the scalar narrowing step afterwards -- and that step, running on a core that
    cannot address a tiled layout, is what used to pin the buffer flat while the tensor
    array wanted it tiled."""
    alu = Alu.from_params(_params())
    for select, shift, expected in ((REQUANT_I8, 3, 1), (SILU, 5, 4), (MUL, 0, 4)):
        op = test_dialect.TestOp()
        record(op, AluOperation(select, shift, unary=select in (REQUANT_I8, SILU)))
        values = dict(alu.extra_setup_values(op))
        assert values["out_bytes"] == expected, f"select {select}"
