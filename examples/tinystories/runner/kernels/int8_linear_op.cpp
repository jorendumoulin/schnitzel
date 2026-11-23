// ExecuTorch kernel for schnitzel::int8_linear.out (defined in
// examples/tinystories/schnitzel_ops.py). Validates and resizes, then hands
// raw pointers to the compute backend in linear_q8.h.
#include "linear_q8.h"

#include <executorch/extension/kernel_util/make_boxed_from_unboxed_functor.h>
#include <executorch/runtime/core/exec_aten/util/tensor_util.h>
#include <executorch/runtime/kernel/kernel_includes.h>

namespace schnitzel {

using executorch::aten::ScalarType;
using executorch::aten::SizesType;
using executorch::aten::Tensor;
using executorch::runtime::Error;
using executorch::runtime::KernelRuntimeContext;

Tensor& int8_linear_out(KernelRuntimeContext& ctx, const Tensor& x, const Tensor& weight,
                        const Tensor& scales, Tensor& out) {
  ET_KERNEL_CHECK(ctx, x.scalar_type() == ScalarType::Float && out.scalar_type() == ScalarType::Float,
                  InvalidArgument, out);
  ET_KERNEL_CHECK(ctx, weight.scalar_type() == ScalarType::Char && weight.dim() == 2, InvalidArgument, out);
  ET_KERNEL_CHECK(ctx, scales.scalar_type() == ScalarType::Float, InvalidArgument, out);
  const int64_t N = weight.size(0), K = weight.size(1);
  ET_KERNEL_CHECK(ctx, x.dim() >= 1 && x.size(x.dim() - 1) == K && scales.numel() == N, InvalidArgument, out);

  // Output has x's shape with the last dim replaced by N (sizes change in prefill).
  SizesType sizes[executorch::runtime::kTensorDimensionLimit];
  for (ssize_t d = 0; d < x.dim(); ++d)
    sizes[d] = x.size(d);
  sizes[x.dim() - 1] = static_cast<SizesType>(N);
  ET_KERNEL_CHECK(ctx,
                  executorch::runtime::resize_tensor(out, {sizes, static_cast<size_t>(x.dim())}) == Error::Ok,
                  InvalidArgument, out);

  linear_q8(x.const_data_ptr<float>(), weight.const_data_ptr<int8_t>(), scales.const_data_ptr<float>(),
            out.mutable_data_ptr<float>(), x.numel() / K, N, K);
  return out;
}

} // namespace schnitzel

EXECUTORCH_LIBRARY(schnitzel, "int8_linear.out", schnitzel::int8_linear_out);
