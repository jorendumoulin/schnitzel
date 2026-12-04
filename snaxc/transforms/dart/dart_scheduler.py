from dataclasses import dataclass

from xdsl.context import Context
from xdsl.dialects import builtin
from xdsl.dialects.builtin import (
    AffineMapAttr,
    ArrayAttr,
    FixedBitwidthType,
    MemRefType,
)
from xdsl.ir import Attribute
from xdsl.passes import ModulePass
from xdsl.pattern_rewriter import (
    PatternRewriter,
    PatternRewriteWalker,
    RewritePattern,
    op_type_rewrite_pattern,
)
from xdsl.utils.hints import isa

from snaxc.dialects import dart
from snaxc.hw import AccContext
from snaxc.hw.accelerators.alu_ops import carry
from snaxc.hw.templated_accelerator import TemplatedAccelerator
from snaxc.ir.dart.access_pattern import Schedule, SchedulePattern
from snaxc.ir.dart.scheduler import (
    is_memory_flexible_enough,
    is_pure_output_stationary,
    scheduler,
)


@dataclass
class AutoflowScheduler(RewritePattern):
    """
    A pass to convert streaming region operations to schedules.

    Here, the operation is scheduled to an accelerator according to the accelerator template.
    """

    ctx: AccContext
    schedule_idx: int | None = None

    @op_type_rewrite_pattern
    def match_and_rewrite(self, op: dart.OperationOp, rewriter: PatternRewriter):
        assert op.accelerator is not None
        accelerator = self.ctx.system.find_accelerator(op.accelerator)
        # A schedulable accelerator is one that declares its access-pattern template.
        # Anything else (the DMA, say) has no template and is not scheduled here.
        if not isinstance(accelerator, TemplatedAccelerator):
            return
        template = accelerator.get_template(op)

        # Make sure tensor operands are memrefs (scalar operands are passed
        # through as 0-rank broadcast streams and don't require bufferization).
        for operand in op.operands:
            if isinstance(operand.type, builtin.TensorType):
                return

        # First, run the stream scheduling algorithm
        schedule_bounds = tuple(op.get_static_pattern_bounds())
        schedule = Schedule(SchedulePattern(schedule_bounds, pattern.data) for pattern in op.patterns.data)

        schedule = schedule.canonicalize()
        element_sizes: list[int] = []
        for oper in op.operands:
            oper_type: Attribute = oper.type
            if isa(oper_type, MemRefType[Attribute]):
                element_type: Attribute = oper_type.element_type
            else:
                element_type = oper_type
            assert isa(element_type, FixedBitwidthType)
            element_sizes.append(element_type.size)
        schedule = scheduler(
            template,
            schedule,
            extra_checks=[
                is_pure_output_stationary,
                lambda t, s: is_memory_flexible_enough(t, s, element_sizes),
                *(accelerator.schedule_checks(op) if isinstance(accelerator, TemplatedAccelerator) else ()),
            ],
        )

        schedule_op = dart.ScheduleOp(
            op.inputs,
            op.outputs,
            ArrayAttr([AffineMapAttr(s.pattern.to_affine_map()) for s in schedule]),
            rewriter.move_region_contents_to_new_regions(op.body),
            schedule[0].bounds,
            [[]],
            op.accelerator,
            op.result_types,
        )

        carry(op, schedule_op)
        rewriter.replace_op(op, schedule_op)


@dataclass(frozen=True)
class DartSchedulerPass(ModulePass):
    name = "dart-scheduler"

    schedule_idx: int | None = None

    def apply(self, ctx: Context, op: builtin.ModuleOp) -> None:
        assert isinstance(ctx, AccContext)
        PatternRewriteWalker(AutoflowScheduler(ctx, self.schedule_idx)).rewrite_module(op)
