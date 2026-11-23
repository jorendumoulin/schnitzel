// CPU implementation of schnitzel::linear_q8: the reference and baseline for
// accelerator implementations.
//
// Parallel over blocks of output rows on executorch's thread pool. Each weight
// row is converted from int8 in registers and used for all M activation rows
// while it is in L1, so weights are streamed from DRAM exactly once per call.
// The dot product keeps kLanes independent partial sums so the compiler can
// vectorize it (NEON on aarch64, SSE/AVX on x86) without -ffast-math.
#include "linear_q8.h"

#include <executorch/extension/threadpool/threadpool.h>

#include <algorithm>

namespace schnitzel {
namespace {

constexpr int64_t kLanes = 16;
constexpr int64_t kRowsPerTask = 32;

inline float dot_q8(const float* x, const int8_t* w, int64_t K) {
  float acc[kLanes] = {};
  int64_t k = 0;
  for (; k + kLanes <= K; k += kLanes)
    for (int64_t j = 0; j < kLanes; ++j)
      acc[j] += x[k + j] * static_cast<float>(w[k + j]);
  float sum = 0.0f;
  for (; k < K; ++k)
    sum += x[k] * static_cast<float>(w[k]);
  for (int64_t j = 0; j < kLanes; ++j)
    sum += acc[j];
  return sum;
}

} // namespace

const char* linear_q8_backend_name() { return "cpu"; }

void linear_q8(const float* x, const int8_t* w, const float* scales, float* y,
               int64_t M, int64_t N, int64_t K) {
  const int64_t tasks = (N + kRowsPerTask - 1) / kRowsPerTask;
  auto run_rows = [&](size_t task) {
    const int64_t n0 = static_cast<int64_t>(task) * kRowsPerTask;
    const int64_t n1 = std::min(N, n0 + kRowsPerTask);
    for (int64_t n = n0; n < n1; ++n) {
      const int8_t* wn = w + n * K;
      for (int64_t m = 0; m < M; ++m)
        y[m * N + n] = scales[n] * dot_q8(x + m * K, wn, K);
    }
  };
  executorch::extension::threadpool::get_threadpool()->run(run_rows, tasks);
}

} // namespace schnitzel
