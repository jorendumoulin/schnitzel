import pytest
from xdsl.context import Context
from xdsl.dialects import arith, builtin, cf, func, scf, test
from xdsl.ir import Block, BlockArgument, SSAValue
from xdsl.parser import Parser

from snaxc.dialects import accfg
from snaxc.inference.trace_acc_state import infer_states

ACC = "acc1"


def test_simple_setup_tracing():
    a, b, c = tuple(BlockArgument(builtin.i32, Block(), i) for i in range(3))

    empty_setup = accfg.SetupOp({}, ACC)

    full_setup = accfg.SetupOp({"A": a, "B": b, "C": c}, ACC, empty_setup)

    # construct if block that sets state
    if_block = scf.IfOp(
        a,
        [accfg.StateType("acc1")],
        [
            s1 := accfg.SetupOp({"A": b}, ACC, full_setup),
            scf.YieldOp(s1),
        ],
        [
            s2 := accfg.SetupOp({"B": c}, ACC, full_setup),
            scf.YieldOp(s2),
        ],
    )

    states = infer_states(builtin.ModuleOp([empty_setup, full_setup, if_block]))

    assert states[empty_setup.out_state] == {}
    assert states[full_setup.out_state] == {"A": a, "B": b, "C": c}
    assert states[s1.out_state] == {"A": b, "B": b, "C": c}  # if block
    assert states[s2.out_state] == {"A": a, "B": c, "C": c}  # else block
    assert states[if_block.results[0]] == {"C": c}


def test_long_setup_chain():
    """A straight-line program's chain of setups is longer than Python's recursion limit."""
    a, b = tuple(BlockArgument(builtin.i32, Block(), i) for i in range(2))
    setups = [accfg.SetupOp({"A": a}, ACC)]
    for i in range(20_000):
        setups.append(accfg.SetupOp({"B": b if i % 2 else a}, ACC, setups[-1]))

    states = infer_states(builtin.ModuleOp(setups))

    assert states[setups[-1].out_state] == {"A": a, "B": b}


def parse(text: str) -> builtin.ModuleOp:
    ctx = Context()
    for dialect in (accfg.ACCFG, arith.Arith, builtin.Builtin, cf.Cf, func.Func, scf.Scf, test.Test):
        ctx.load_dialect(dialect)
    return Parser(ctx, text).parse_module()


def named(module: builtin.ModuleOp, name: str) -> SSAValue:
    """The value printed as ``%name``."""
    for op in module.walk():
        for value in op.results:
            if value.name_hint == name:
                return value
        for region in op.regions:
            for block in region.blocks:
                for value in block.args:
                    if value.name_hint == name:
                        return value
    raise KeyError(name)


def test_loop():
    """A loop that may run zero times only knows what holds both before and after its body."""
    module = parse(
        """
        func.func @f(%a: i32, %b: i32, %c: i32, %lb: index, %ub: index, %step: index) {
          %init = accfg.setup "acc1" to ("A" = %a : i32, "B" = %b : i32) : !accfg.state<"acc1">
          %out = scf.for %i = %lb to %ub step %step iter_args(%header = %init) -> (!accfg.state<"acc1">) {
            %body = accfg.setup "acc1" from %header to ("B" = %c : i32) : !accfg.state<"acc1">
            scf.yield %body : !accfg.state<"acc1">
          }
          func.return
        }
        """
    )
    states = infer_states(module)
    a, c = named(module, "a"), named(module, "c")

    assert states[named(module, "header")] == {"A": a}
    assert states[named(module, "body")] == {"A": a, "B": c}
    assert states[named(module, "out")] == {"A": a}


def test_branches():
    """Where branches meet, the fields both paths set to the same value are known."""
    module = parse(
        """
        func.func @f(%a: i32, %b: i32, %c: i32, %cond: i1) {
          %entry = accfg.setup "acc1" to ("A" = %a : i32) : !accfg.state<"acc1">
          cf.cond_br %cond, ^left(%entry : !accfg.state<"acc1">), ^right(%entry : !accfg.state<"acc1">)
        ^left(%l: !accfg.state<"acc1">):
          %l2 = accfg.setup "acc1" from %l to ("B" = %b : i32, "C" = %c : i32) : !accfg.state<"acc1">
          cf.br ^join(%l2 : !accfg.state<"acc1">)
        ^right(%r: !accfg.state<"acc1">):
          %r2 = accfg.setup "acc1" from %r to ("B" = %b : i32, "C" = %a : i32) : !accfg.state<"acc1">
          cf.br ^join(%r2 : !accfg.state<"acc1">)
        ^join(%joined: !accfg.state<"acc1">):
          func.return
        }
        """
    )
    states = infer_states(module)

    assert states[named(module, "joined")] == {"A": named(module, "a"), "B": named(module, "b")}


def test_unmodeled_state():
    """A state from an op the analysis does not know cannot be built on."""
    module = parse(
        """
        func.func @f(%a: i32) {
          %unknown = "test.op"() : () -> !accfg.state<"acc1">
          %s = accfg.setup "acc1" from %unknown to ("A" = %a : i32) : !accfg.state<"acc1">
          func.return
        }
        """
    )
    with pytest.raises(ValueError, match="result of test.op"):
        infer_states(module)
