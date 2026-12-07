// Run an elementwise operator that snaxc dispatched to the vector unit.
//
// Unlike tests/operators/vector, which programs the AluAccelerator's CSRs by
// hand, this one is compiled from a `linalg.generic`: snaxc reads the body,
// recognises an operation the datapath implements, and emits the streamer
// configuration and the datapath selector itself. That is the difference
// between validating the hardware and being able to compile for it.
#include <memref.hh>
#include <runtime.h>
#include <stdalign.h>
#include <stdint.h>

// A unary pass (silu, requantI8) reads no B operand, so the generated function
// has one fewer argument. Same harness either way; the shape of the call is
// what changes.
#ifndef AE_I8_OUT
#define AE_I8_OUT 0
#endif

#ifndef AE_UNARY
#define AE_UNARY 0
#endif

#if AE_UNARY
#if AE_I8_OUT
extern "C" void _mlir_ciface_alu_elt(MemRefDescriptor<int8_t, 2> *result,
                                     MemRefDescriptor<int32_t, 2> *a);
#else
extern "C" void _mlir_ciface_alu_elt(MemRefDescriptor<int32_t, 2> *result,
                                     MemRefDescriptor<int32_t, 2> *a);
#endif
#else
extern "C" void _mlir_ciface_alu_elt(MemRefDescriptor<int32_t, 2> *result,
                                     MemRefDescriptor<int32_t, 2> *a,
                                     MemRefDescriptor<int32_t, 2> *b);
#endif

#ifndef AE_ROWS
#define AE_ROWS 8
#endif
#ifndef AE_COLS
#define AE_COLS 32
#endif

alignas(64) int32_t a_data[AE_ROWS * AE_COLS] = {0};
MemRefDescriptor<int32_t, 2> a = {
    a_data, a_data, 0, {AE_ROWS, AE_COLS}, {AE_COLS, 1}};

alignas(64) int32_t b_data[AE_ROWS * AE_COLS] = {0};
MemRefDescriptor<int32_t, 2> b = {
    b_data, b_data, 0, {AE_ROWS, AE_COLS}, {AE_COLS, 1}};

#if AE_I8_OUT
MemRefDescriptor<int8_t, 2> result;
#else
MemRefDescriptor<int32_t, 2> result;
#endif

int main() {
#if AE_UNARY
  _mlir_ciface_alu_elt(&result, &a);
#else
  _mlir_ciface_alu_elt(&result, &a, &b);
#endif
  cluster_sync();
  htif_exit(0);
}
