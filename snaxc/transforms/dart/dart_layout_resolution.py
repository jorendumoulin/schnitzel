from dataclasses import dataclass

import numpy as np
from xdsl.context import Context
from xdsl.dialects import builtin
from xdsl.dialects.builtin import AffineMapAttr, ArrayAttr, MemRefType
from xdsl.ir import Operation
from xdsl.ir.affine import AffineMap
from xdsl.passes import ModulePass
from xdsl.pattern_rewriter import (
    PatternRewriter,
    PatternRewriteWalker,
    RewritePattern,
    op_type_rewrite_pattern,
)

from snaxc.dialects import dart
from snaxc.hw.acc_context import AccContext
from snaxc.hw.templated_accelerator import TemplatedAccelerator
from snaxc.util.subviews import base_pointer
from snaxc.ir.dart.access_pattern import Schedule, SchedulePattern
from snaxc.ir.dart.affine_transform import AffineTransform
from snaxc.hw.accelerators.alu_ops import carry


@dataclass
class LayoutResolution(RewritePattern):
    """
    Applies layout resolution by converting a ScheduleOp (mapping the iteration
    space to the operand index space) into an AccessOp (mapping the iteration space
    to memory), using a certain memory layout of the memref operands of the operation.
    """

    ctx: AccContext

    @op_type_rewrite_pattern
    def match_and_rewrite(self, op: dart.ScheduleOp, rewriter: PatternRewriter):
        bounds = [x.value.data for x in op.bounds.data]
        schedule = Schedule(SchedulePattern(bounds, pattern.data) for pattern in op.patterns)

        assert op.accelerator is not None
        accelerator = self.ctx.system.find_accelerator(op.accelerator)
        assert isinstance(accelerator, TemplatedAccelerator)

        schedule = accelerator.transform_schedule(schedule)

        # small function to generate a list of n zeros with the i-th element 1
        # for example n = 4, i = 1  -> [0, 1, 0, 0]
        def generate_one_list(n: int, i: int):
            return [1 if j == i else 0 for j in range(n)]

        access_patterns: list[AffineMap] = []

        # Do this for every operand:
        for operand in range(len(op.operands)):
            # Mapping from data to memory:
            assert isinstance(memref_type := op.operands[operand].type, MemRefType)

            # Mapping from access to data:
            access_data_map: AffineMap = schedule[operand].pattern.to_affine_map()

            if memref_type.get_num_dims() == 0:
                # 0-rank (broadcast) operand: no spatial axis, so the
                # access→memory map is constant 0 across the schedule's
                # iteration space. Skip `get_affine_map_in_bytes` (which
                # rejects empty shapes) and emit an empty (0×num_dims)
                # pattern matrix directly.
                empty = np.zeros((0, access_data_map.num_dims), dtype=int)
                access_patterns.append(AffineTransform(empty, np.array([], dtype=int)).to_affine_map())
                continue

            # Mapping from data to memory:
            data_mem_map: AffineMap = memref_type.get_affine_map_in_bytes()

            # Mapping from access to memory:
            access_mem_map: AffineMap = data_mem_map.compose(access_data_map)

            # A subview's offset is a base-address shift, not part of the access pattern:
            # bind the symbols to zero here and fold them into the pointer below.
            symbols = (0,) * access_mem_map.num_symbols
            origin = access_mem_map.eval([0] * access_mem_map.num_dims, symbols)[0]

            strides: list[int] = []

            for i in range(access_mem_map.num_dims):
                point = generate_one_list(access_mem_map.num_dims, i)
                strides.append(access_mem_map.eval(point, symbols)[0] - origin)

            access_patterns.append(AffineTransform(np.array([strides]), np.array([0])).to_affine_map())

        pointer_ops: list[Operation] = []
        new_inputs = [base_pointer(input, pointer_ops) for input in op.inputs]
        new_outputs = [base_pointer(output, pointer_ops) for output in op.outputs]

        new_patterns = ArrayAttr([AffineMapAttr(map) for map in access_patterns])

        access_pattern_op = dart.AccessPatternOp(
            new_inputs,
            new_outputs,
            new_patterns,
            rewriter.move_region_contents_to_new_regions(op.body),
            op.bounds,
            op.accelerator,
            op.result_types,
        )
        carry(op, access_pattern_op)
        rewriter.replace_op(op, [*pointer_ops, access_pattern_op], access_pattern_op.results)


@dataclass(frozen=True)
class DartLayoutResolutionPass(ModulePass):
    name = "dart-layout-resolution"

    def apply(self, ctx: Context, op: builtin.ModuleOp) -> None:
        assert isinstance(ctx, AccContext)
        PatternRewriteWalker(LayoutResolution(ctx)).rewrite_module(op)
