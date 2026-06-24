from xdsl.context import Context
from xdsl.dialects import builtin
from xdsl.dialects.linalg.attrs import IteratorTypeAttr
from xdsl.dialects.linalg.ops import GenericOp as LinalgGenericOp
from xdsl.ir.affine import AffineMap
from xdsl.passes import ModulePass
from xdsl.pattern_rewriter import (
    PatternRewriter,
    PatternRewriteWalker,
    RewritePattern,
    op_type_rewrite_pattern,
)

from snaxc.hw import AccContext
from snaxc.hw.accelerators.tensorcore import TensorCore

# A matmul generic: dims (m, n, k); A=(m,k), B=(k,n), out=(m,n); iterators parallel,parallel,reduction.
_A_MAP = AffineMap.from_callable(lambda m, n, k: (m, k))
_B_MAP = AffineMap.from_callable(lambda m, n, k: (k, n))
_OUT_MAP = AffineMap.from_callable(lambda m, n, k: (m, n))


class DispatchLinalgTensorCorePattern(RewritePattern):
    """Dispatch a matmul ``linalg.generic`` to the TensorCore by tagging it with the
    conventional ``<acc>_stream`` ``library_call`` marker, so ``convert-linalg-to-dart``
    streamifies it onto the accelerator (the analogue of ``dispatch-linalg-phs`` for PHS).
    Un-tagged generics fall through to RISC-V — which is why the gemm previously ran in
    software instead of on the TensorCore (see docs/schnitzel-tensorcore-gemm-bug.md)."""

    @op_type_rewrite_pattern
    def match_and_rewrite(self, op: LinalgGenericOp, rewriter: PatternRewriter):
        if op.library_call:
            return  # already claimed by another dispatch pass

        # iterator pattern: exactly (parallel, parallel, reduction)
        iters = op.iterator_types.data
        if tuple(it.data for it in iters) != (
            IteratorTypeAttr.parallel().data,
            IteratorTypeAttr.parallel().data,
            IteratorTypeAttr.reduction().data,
        ):
            return

        maps = [m.data for m in op.indexing_maps.data]
        if not maps or maps[-1] != _OUT_MAP:
            return
        two_d_inputs = [m for m in maps[:-1] if m.num_dims == 3 and len(m.results) == 2]
        if _A_MAP not in two_d_inputs or _B_MAP not in two_d_inputs:
            return

        op.library_call = builtin.StringAttr("tensorcore_stream")


class DispatchLinalgTensorCore(ModulePass):
    """Mark matmul generics for the TensorCore. No-op when no TensorCore is configured."""

    name = "dispatch-linalg-tensorcore"

    def apply(self, ctx: Context, op: builtin.ModuleOp) -> None:
        assert isinstance(ctx, AccContext)
        if not any(isinstance(a, TensorCore) for a in ctx.system.iter_accelerators()):
            return
        PatternRewriteWalker(
            DispatchLinalgTensorCorePattern(), apply_recursively=False
        ).rewrite_module(op)
