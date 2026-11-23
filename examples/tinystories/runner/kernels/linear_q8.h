// Compute backend for schnitzel::int8_linear.
//
//   y[m, n] = scales[n] * sum_k x[m, k] * w[n, k]
//
//   x:      float32 [M, K]  row-major activations (M = 1 during decode)
//   w:      int8    [N, K]  row-major weights, symmetric per-row quantized
//   scales: float32 [N]
//   y:      float32 [M, N]
//
// This is the boundary to an accelerator: the executorch kernel
// (int8_linear_op.cpp) only validates and resizes tensors and then calls this
// function. Swap the implementation by linking a different source file.
#pragma once

#include <cstdint>

namespace schnitzel {

// Name of the linked implementation, printed by the runner.
const char* linear_q8_backend_name();

void linear_q8(const float* x, const int8_t* w, const float* scales, float* y,
               int64_t M, int64_t N, int64_t K);

} // namespace schnitzel
