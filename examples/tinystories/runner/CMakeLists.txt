# tinystories_llm: LLM runner with the schnitzel custom ops, built against an
# executorch install from the submodule (cmake --preset llm-release ... --target install).
#
#   cmake -S examples/tinystories/runner -B build/tinystories-llm/<target> \
#     -DCMAKE_PREFIX_PATH=<executorch install> [-DCMAKE_TOOLCHAIN_FILE=cmake/aarch64-linux-toolchain.cmake]
#
# If the install was built with EXECUTORCH_ENABLE_EVENT_TRACER=ON, ETDump
# support (--etdump) is enabled automatically.
cmake_minimum_required(VERSION 3.24)
project(tinystories_llm CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(executorch CONFIG REQUIRED FIND_ROOT_PATH_BOTH)
# Source tree (for Utils.cmake and non-installed headers); set after find_package,
# which would otherwise treat EXECUTORCH_ROOT as a package search root.
set(EXECUTORCH_ROOT ${CMAKE_CURRENT_SOURCE_DIR}/../../../submodules/executorch)
include(${EXECUTORCH_ROOT}/tools/cmake/Utils.cmake)

# Custom ops. LINEAR_Q8_IMPL selects the compute backend behind linear_q8.h.
set(LINEAR_Q8_IMPL kernels/linear_q8_cpu.cpp CACHE STRING "linear_q8 implementation source")
add_library(schnitzel_ops STATIC kernels/int8_linear_op.cpp ${LINEAR_Q8_IMPL})
target_link_libraries(schnitzel_ops PUBLIC executorch_core extension_threadpool)
target_compile_options(schnitzel_ops PRIVATE -O3)
executorch_target_link_options_shared_lib(schnitzel_ops)

# Kernel libraries register themselves at load time; keep them whole.
set(kernel_libs schnitzel_ops optimized_native_cpu_ops_lib quantized_ops_lib custom_ops xnnpack_backend)
foreach(lib ${kernel_libs})
  if(NOT lib STREQUAL "schnitzel_ops")
    executorch_target_link_options_shared_lib(${lib})
  endif()
endforeach()

add_executable(tinystories_llm main.cpp)
target_include_directories(tinystories_llm PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}
                                                   ${EXECUTORCH_ROOT}/extension/llm/tokenizers/include)
target_link_libraries(
  tinystories_llm
  PRIVATE executorch
          extension_llm_runner
          extension_module
          extension_data_loader
          extension_tensor
          extension_flat_tensor
          extension_threadpool
          tokenizers::tokenizers
          ${kernel_libs})

if(TARGET etdump)
  target_link_libraries(tinystories_llm PRIVATE etdump)
  target_compile_definitions(tinystories_llm PRIVATE ET_EVENT_TRACER_ENABLED)
  # etdump_flatcc.h is not installed; take it from the source tree like llama_main does.
  target_include_directories(tinystories_llm PRIVATE ${EXECUTORCH_ROOT}/..)
  message(STATUS "ETDump support: on")
else()
  message(STATUS "ETDump support: off (install built without EXECUTORCH_ENABLE_EVENT_TRACER)")
endif()
