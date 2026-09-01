from dataclasses import dataclass

from xdsl.context import Context
from xdsl.dialects import builtin
from xdsl.dialects.arith import ConstantOp
from xdsl.ir import Operation, SSAValue
from xdsl.passes import ModulePass
from xdsl.pattern_rewriter import (
    PatternRewriter,
    PatternRewriteWalker,
    RewritePattern,
    op_type_rewrite_pattern,
)

from snaxc.dialects import snax_stream
from snaxc.dialects.accfg import AwaitOp, LaunchOp, SetupOp
from snaxc.hw import AccContext
from snaxc.hw.accelerators.dma import Dma
from snaxc.hw.templated_accelerator import TemplatedAccelerator


@dataclass
class ConvertStreamToAccfgPattern(RewritePattern):
    ctx: AccContext

    @op_type_rewrite_pattern
    def match_and_rewrite(self, op: snax_stream.StreamingRegionOp, rewriter: PatternRewriter):
        dynamic_operands = [x for x in op.dynamic_operands]
        accelerator = self.ctx.system.find_accelerator(op.accelerator)
        if not isinstance(accelerator, Dma | TemplatedAccelerator):
            return
        setup_vals: dict[str, SSAValue | Operation] = {}
        ops_to_add: list[Operation] = []
        operands = (*op.inputs, *op.outputs)
        patterns = op.stride_patterns.data
        # Which operand configures which streamer. Not always positional: an accelerator
        # may have more streamer ports than the operation has operands.
        order = accelerator.streamer_operand_order(len(operands))
        assert len(order) == len(tuple(accelerator.streamers)), (
            f"{accelerator.name} maps {len(order)} operands onto "
            f"{len(tuple(accelerator.streamers))} streamers"
        )
        for index, streamer in zip(order, accelerator.streamers, strict=True):
            operand, pattern = operands[index], patterns[index]
            # address:
            setup_vals[streamer.addr_params()] = operand

            def add_setup_op(val: int, param: str):
                if val == builtin.DYNAMIC_INDEX:
                    val_op = dynamic_operands.pop(0)
                else:
                    val_op = ConstantOp.from_int_and_width(val, 32)
                    ops_to_add.append(val_op)
                setup_vals[param] = val_op

            # upper bounds
            for ub, ub_param in zip(reversed(pattern.upper_bounds.data), streamer.ub_params(), strict=True):
                add_setup_op(ub.data, ub_param)

            # temporal strides
            for ts, ts_param in zip(reversed(pattern.temporal_strides.data), streamer.ts_params(), strict=True):
                add_setup_op(ts.data, ts_param)

            # spatial strides
            for ss, ss_param in zip(reversed(pattern.spatial_strides.data), streamer.ss_params(), strict=True):
                add_setup_op(ss.data, ss_param)

        # Non-streamer configuration: a fixed-function unit also has to be told which
        # operation to perform. Asked of the accelerator so this pass stays agnostic.
        for param, value in accelerator.extra_setup_values(op):
            val_op = ConstantOp.from_int_and_width(value, 32)
            ops_to_add.append(val_op)
            setup_vals[param] = val_op

        # get all remaining ops from streaming op body
        body_ops = [o for o in op.body.block.ops]
        for o in body_ops:
            o.detach()

        setup_op = SetupOp(setup_vals, accelerator.name)

        c1 = ConstantOp.from_int_and_width(1, 32)
        rewriter.replace_op(
            op,
            (
                *ops_to_add,
                *body_ops,
                setup_op,
                c1,
                token := LaunchOp([c1], [accelerator.launch_param()], setup_op),
                AwaitOp(token),
            ),
        )


@dataclass(frozen=True)
class ConvertStreamToAccfgPass(ModulePass):
    name = "convert-stream-to-accfg"

    def apply(self, ctx: Context, op: builtin.ModuleOp) -> None:
        assert isinstance(ctx, AccContext)
        PatternRewriteWalker(ConvertStreamToAccfgPattern(ctx)).rewrite_module(op)
