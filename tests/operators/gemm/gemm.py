import os
from collections.abc import Sequence

from xdsl.builder import Builder
from xdsl.dialects.arith import ConstantOp
from xdsl.dialects.builtin import (
    ModuleOp,
    TensorType,
    i8,
    i32,
)
from xdsl.dialects.func import FuncOp, ReturnOp
from xdsl.dialects.linalg import QuantizedMatmulOp
from xdsl.dialects.tensor import EmptyOp
from xdsl.ir import BlockArgument


def gemm(m: int = 16, n: int = 16, k: int = 16):
    # Define Variables For Program:
    a_type = TensorType(i8, (m, k))
    b_type = TensorType(i8, (k, n))
    output_type = TensorType(i32, (m, n))

    # Define Program:
    @Builder.implicit_region([a_type, b_type])
    def func_body(args: Sequence[BlockArgument]) -> None:
        c0 = ConstantOp.from_int_and_width(0, 32)
        empty_tensor = EmptyOp([], output_type)
        result = QuantizedMatmulOp([args[0], args[1], c0.result, c0.result], empty_tensor.results)
        ReturnOp(result)

    function = FuncOp.from_region("gemm", [a_type, b_type], [output_type], func_body)

    return ModuleOp([function])


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="Emit a linalg.quantized_matmul GEMM module.")
    p.add_argument("--m", type=int, default=16)
    p.add_argument("--k", type=int, default=16)
    p.add_argument("--n", type=int, default=16)
    p.add_argument("-o", "--output", default=os.path.splitext(os.path.basename(__file__))[0] + ".mlir")
    args = p.parse_args()

    with open(args.output, "w") as output_file:
        output_file.write(str(gemm(m=args.m, n=args.n, k=args.k)))
