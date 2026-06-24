import os
from collections.abc import Sequence

from xdsl.builder import Builder
from xdsl.dialects import arith
from xdsl.dialects.builtin import (
    AffineMapAttr,
    ArrayAttr,
    ModuleOp,
    TensorType,
    i8,
    i32,
)
from xdsl.dialects.func import FuncOp, ReturnOp
from xdsl.dialects.linalg.attrs import IteratorTypeAttr
from xdsl.dialects.linalg.ops import GenericOp as LinalgGenericOp
from xdsl.dialects.linalg.ops import YieldOp as LinalgYieldOp
from xdsl.dialects.tensor import EmptyOp
from xdsl.ir import BlockArgument
from xdsl.ir.affine import AffineDimExpr, AffineMap


def gemm(m: int = 16, n: int = 16, k: int = 16):
    # A plain int8 -> int32 matmul C[m,n] = A[m,k] @ B[k,n] as a `linalg.generic` with 3
    # streamable operands (A, B, C). This matches what the TensorCore actually computes
    # (RTL: dMat[m][n] = Σ_k A[m][k]·B[k][n] + C; no zero-point subtraction) and what
    # `gemm_test.py` checks (`a @ b`). The previous `linalg.quantized_matmul` carried two extra
    # zero-point operands the TensorCore has no streamer for (5 operands vs 3 streamers), which
    # is why it never dispatched to the accelerator (it fell back to a software loop). With
    # zp = 0 the two forms are numerically identical.
    a_type = TensorType(i8, (m, k))
    b_type = TensorType(i8, (k, n))
    output_type = TensorType(i32, (m, n))

    @Builder.implicit_region([a_type, b_type])
    def func_body(args: Sequence[BlockArgument]) -> None:
        empty_tensor = EmptyOp([], output_type)

        # matmul reduction body: acc += extsi(a) * extsi(b)
        @Builder.implicit_region((i8, i8, i32))
        def matmul_body(body_args: Sequence[BlockArgument]) -> None:
            a32 = arith.ExtSIOp(body_args[0], i32)
            b32 = arith.ExtSIOp(body_args[1], i32)
            prod = arith.MuliOp(a32, b32)
            acc = arith.AddiOp(body_args[2], prod)
            LinalgYieldOp(acc)

        d0, d1, d2 = (AffineDimExpr(i) for i in range(3))  # d0=m, d1=n, d2=k
        result = LinalgGenericOp(
            inputs=[args[0], args[1]],
            outputs=[empty_tensor.results[0]],
            body=matmul_body,
            indexing_maps=[
                AffineMapAttr(AffineMap(3, 0, (d0, d2))),  # A: (m, k)
                AffineMapAttr(AffineMap(3, 0, (d2, d1))),  # B: (k, n)
                AffineMapAttr(AffineMap(3, 0, (d0, d1))),  # C: (m, n)
            ],
            iterator_types=ArrayAttr(
                [IteratorTypeAttr.parallel(), IteratorTypeAttr.parallel(), IteratorTypeAttr.reduction()]
            ),
            result_types=(output_type,),
        )
        ReturnOp(result)

    function = FuncOp.from_region("gemm", [a_type, b_type], [output_type], func_body)

    return ModuleOp([function])


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="Emit an int8->int32 matmul (linalg.generic) GEMM module.")
    p.add_argument("--m", type=int, default=16)
    p.add_argument("--k", type=int, default=16)
    p.add_argument("--n", type=int, default=16)
    p.add_argument("-o", "--output", default=os.path.splitext(os.path.basename(__file__))[0] + ".mlir")
    args = p.parse_args()

    with open(args.output, "w") as output_file:
        output_file.write(str(gemm(m=args.m, n=args.n, k=args.k)))
