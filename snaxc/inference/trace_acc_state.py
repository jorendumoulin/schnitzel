"""
This inference helpers are used to figure out which values are
present at which points in the IR.

Example inference results:

```
accfg.setup(A = %1, B = %2)  // previous state = {}
// ...
accfg.setup(A = %3, C = %1)  // previous state = {A = %1, B = %2}
```

Uses the xdsl DataFlowAnalysis utility to solve this problem for an entire program at once.
"""

from collections.abc import Iterable, Sequence

from xdsl.analysis.dataflow import AnalysisState, ChangeResult, DataFlowAnalysis, DataFlowSolver, ProgramPoint
from xdsl.context import Context
from xdsl.dialects import cf, func, scf
from xdsl.ir import Block, Operation, Region, SSAValue

from snaxc.dialects import accfg

State = dict[str, SSAValue]


def infer_states(op: Operation) -> dict[SSAValue, State]:
    """
    The known fields of every accelerator state defined inside ``op``, by state value.

    States that no path from the entry of a function reaches are left out. Raises if a state
    that something depends on comes from an op this analysis does not model.
    """
    solver = DataFlowSolver(Context())
    solver.load(AccfgStateAnalysis)
    solver.initialize_and_run(op)
    states: dict[SSAValue, State] = {}
    for value in _state_values(op):
        lattice = solver.lookup_state(value, KnownFields)
        if lattice is not None and lattice.state is not None:
            states[value] = lattice.state
    return states


class KnownFields(AnalysisState[SSAValue]):
    """The fields known to be set in a state value, and their values. None until a path
    reaches the value."""

    def __init__(self, anchor: SSAValue):
        super().__init__(anchor)
        self.state: State | None = None

    def meet(self, state: State) -> ChangeResult:
        """Also reach this value with ``state``: keep the fields both agree on."""
        new = dict(state) if self.state is None else state_intersection(self.state, state)
        if new == self.state:
            return ChangeResult.NO_CHANGE
        self.state = new
        return ChangeResult.CHANGE

    def __str__(self) -> str:
        return "unreached" if self.state is None else str(self.state)


class AccfgStateAnalysis(DataFlowAnalysis):
    """
    Visiting an op reads the states it depends on, which re-visits it when they change, and
    passes its states on to the values they flow into.
    """

    def initialize(self, op: Operation) -> None:
        for inner in op.walk():
            self._check_modeled(inner)
        # visit in program order, so straight-line code settles in one sweep
        for inner in op.walk():
            self.visit(ProgramPoint.before(inner))

    def visit(self, point: ProgramPoint) -> None:
        op = point.op
        assert op is not None, "this analysis only visits ops"
        match op:
            case accfg.SetupOp(in_state=None):
                self._send(op.out_state, dict(op.iter_params()))
            case accfg.SetupOp(in_state=in_state) if in_state is not None:
                state = self._read(in_state, op)
                if state is not None:
                    self._send(op.out_state, {**state, **dict(op.iter_params())})
            case accfg.NoOp():
                # a core without the accelerator knows nothing about its state
                self._send(op.result, {})
            case func.FuncOp():
                # nothing is known about the state a function is called with
                if op.body.first_block is not None:
                    for arg in op.body.first_block.args:
                        self._send(arg, {})
            case scf.ForOp():
                # into the first iteration, and out of the loop if it runs zero times
                self._pass_on(op, op.iter_args, op.body.block.args[1:], op.results)
            case scf.WhileOp():
                self._pass_on(op, op.arguments, op.before_region.block.args)
            case scf.YieldOp():
                self._yield(op)
            case scf.ConditionOp():
                loop = op.parent_op()
                assert isinstance(loop, scf.WhileOp)
                self._pass_on(op, op.args, loop.after_region.block.args, loop.results)
            case _:
                for successor, args in _branch_edges(op) or []:
                    self._pass_on(op, args, successor.args)

    def _yield(self, op: scf.YieldOp) -> None:
        match op.parent_op():
            case scf.ForOp() as loop:
                # into the next iteration, and out of the loop after the last
                self._pass_on(op, op.operands, loop.body.block.args[1:], loop.results)
            case scf.IfOp() | scf.IndexSwitchOp() as branch:
                self._pass_on(op, op.operands, branch.results)
            case scf.WhileOp() as loop:
                self._pass_on(op, op.operands, loop.before_region.block.args)
            case _:
                pass  # _check_modeled rejects yielding states anywhere else

    def _pass_on(self, op: Operation, values: Sequence[SSAValue], *targets: Sequence[SSAValue]) -> None:
        """Pass the states in ``values`` to the matching values of each of ``targets``."""
        for target in targets:
            for value, into in zip(values, target, strict=True):
                if _is_state(value):
                    state = self._read(value, op)
                    if state is not None:
                        self._send(into, state)

    def _read(self, value: SSAValue, op: Operation) -> State | None:
        """The state of ``value`` so far; ``op`` is visited again when it changes."""
        lattice = self.get_or_create_state(value, KnownFields)
        self.add_dependency(lattice, ProgramPoint.before(op))
        return lattice.state

    def _send(self, value: SSAValue, state: State) -> None:
        lattice = self.get_or_create_state(value, KnownFields)
        self.propagate_if_changed(lattice, lattice.meet(state))

    def _check_modeled(self, op: Operation) -> None:
        """Raise if ``op`` passes on a state whose origin this analysis does not model."""
        for operand in op.operands:
            if _is_state(operand) and _passes_on(op) and (reason := _unmodeled(operand)) is not None:
                raise ValueError(f"Cannot infer the state {operand}: {reason}")
        if isinstance(op, scf.YieldOp) and any(_is_state(v) for v in op.operands):
            if not isinstance(op.parent_op(), scf.ForOp | scf.IfOp | scf.IndexSwitchOp | scf.WhileOp):
                raise ValueError(f"Cannot follow a state yielded to {op.parent_op()}")


def _passes_on(op: Operation) -> bool:
    """Does ``op`` pass the states it uses on to other values?"""
    known_branch = bool(op.successors) and _branch_edges(op) is not None
    return known_branch or isinstance(op, accfg.SetupOp | scf.ForOp | scf.WhileOp | scf.YieldOp | scf.ConditionOp)


def _unmodeled(value: SSAValue) -> str | None:
    """Why the analysis cannot know where ``value`` comes from; None if it can."""
    owner = value.owner
    if isinstance(owner, Operation):
        if isinstance(owner, accfg.SetupOp | accfg.NoOp | scf.IfOp | scf.IndexSwitchOp | scf.ForOp | scf.WhileOp):
            return None
        return f"it is a result of {owner.name}"
    region = owner.parent
    parent = owner.parent_op()
    if region is not None and owner is not region.first_block:
        for predecessor in owner.predecessors():
            terminator = predecessor.last_op
            if terminator is None or _branch_edges(terminator) is None:
                return f"{terminator.name if terminator else 'an empty block'} branches to its block"
        return None
    if isinstance(parent, func.FuncOp | scf.ForOp | scf.WhileOp):
        return None
    return f"it is an argument of a {parent.name if parent else 'detached'} region"


def _branch_edges(op: Operation) -> list[tuple[Block, tuple[SSAValue, ...]]] | None:
    """The blocks ``op`` branches to, each with the values it passes; None for a branch op
    this analysis does not know."""
    match op:
        case cf.BranchOp():
            return [(op.successor, tuple(op.arguments))]
        case cf.ConditionalBranchOp():
            return [(op.then_block, tuple(op.then_arguments)), (op.else_block, tuple(op.else_arguments))]
        case cf.SwitchOp():
            edges = [(op.default_block, tuple(op.default_operands))]
            start = 0
            for block, size in zip(op.case_blocks, op.case_operand_segments.get_values(), strict=True):
                edges.append((block, tuple(op.case_operands[start : start + size])))
                start += size
            return edges
        case _ if op.successors:
            return None
        case _:
            return []


def _state_values(op: Operation) -> Iterable[SSAValue]:
    """Every accelerator state defined inside ``op``."""
    for inner in op.walk():
        if inner is not op:
            yield from (result for result in inner.results if _is_state(result))
        for region in inner.regions:
            for block in region.blocks:
                yield from (arg for arg in block.args if _is_state(arg))


def _is_state(value: SSAValue) -> bool:
    return isinstance(value.type, accfg.StateType)


def state_intersection(a: State, b: State) -> State:
    return {k: a[k] for k in a if a[k] == b.get(k)}


def all_setup_ops_in_region(region: Region, accel: str) -> Iterable[State]:
    """
    Walk the region and look for all instances of a SetupOp, yield the fields
    that the setup op is setting up.
    """
    for op in region.walk():
        if isinstance(op, accfg.SetupOp):
            if op.accelerator.data != accel:
                continue
            yield {name: val for name, val in op.iter_params()}
