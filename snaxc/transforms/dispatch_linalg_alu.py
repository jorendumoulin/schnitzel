from xdsl.context import Context
from xdsl.dialects import builtin
from xdsl.dialects.linalg.attrs import IteratorTypeAttr
from xdsl.dialects.linalg.ops import GenericOp as LinalgGenericOp
from xdsl.ir.affine import AffineDimExpr
from xdsl.passes import ModulePass
from xdsl.pattern_rewriter import (
    PatternRewriter,
    PatternRewriteWalker,
    RewritePattern,
    op_type_rewrite_pattern,
)

from snaxc.hw import AccContext
from snaxc.hw.accelerators.alu import Alu
from snaxc.hw.accelerators.alu_ops import match_body, record


class DispatchLinalgAluPattern(RewritePattern):
    """Dispatch an elementwise ``linalg.generic`` to the vector unit.

    Two conditions, and both are about what the hardware can actually do. The *iteration*
    must be elementwise -- every iterator parallel, since the unit has no reduction, and
    every operand identity-indexed, since it has no broadcast and no reuse. And the *body*
    must be an operation the datapath implements, which ``match_body`` decides by reading
    the arithmetic rather than trusting an annotation.

    A body the datapath cannot do falls through to RISC-V, which is the right answer: the
    alternative is claiming a lowering the hardware does not have.
    """

    @op_type_rewrite_pattern
    def match_and_rewrite(self, op: LinalgGenericOp, rewriter: PatternRewriter):
        if op.library_call:
            return  # already claimed by another dispatch pass

        parallel = IteratorTypeAttr.parallel().data
        if any(it.data != parallel for it in op.iterator_types.data):
            return

        # Every operand read with the same identity map: pure elementwise.
        maps = [m.data for m in op.indexing_maps.data]
        if not maps or any(m != maps[0] for m in maps):
            return
        rank = len(maps[0].results)
        if maps[0].num_dims != rank or any(
            not isinstance(r, AffineDimExpr) or r.position != i
            for i, r in enumerate(maps[0].results)
        ):
            return

        matched = match_body(op.body.block)
        if matched is None:
            return  # the datapath cannot do this; leave it for RISC-V

        # The body is read here and gone later -- the dart pipeline drops it, since an
        # accelerator's template already says what it computes -- so record the decision.
        record(op, matched)
        op.library_call = builtin.StringAttr("alu_stream")


class DispatchLinalgAlu(ModulePass):
    """Mark elementwise generics for the vector unit. No-op when no Alu is configured."""

    name = "dispatch-linalg-alu"

    def apply(self, ctx: Context, op: builtin.ModuleOp) -> None:
        assert isinstance(ctx, AccContext)
        if not any(isinstance(a, Alu) for a in ctx.system.iter_accelerators()):
            return
        PatternRewriteWalker(DispatchLinalgAluPattern(), apply_recursively=False).rewrite_module(op)
