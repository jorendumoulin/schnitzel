# Host-only TinyStories runner, linked against the prebuilt ExecuTorch runtime
# that ships in the executorch pip wheel. That keeps the runtime at exactly the
# same version as the exporter in export.py.
cmake_minimum_required(VERSION 3.28)
project(tinystories CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

# Find the wheel's CMake package via the active Python (e.g. `pixi run`).
if(NOT executorch_DIR)
  find_package(Python3 REQUIRED COMPONENTS Interpreter)
  execute_process(
    COMMAND ${Python3_EXECUTABLE} -c
      "import importlib.util as u; print(u.find_spec('executorch').submodule_search_locations[0])"
    OUTPUT_VARIABLE _et_root OUTPUT_STRIP_TRAILING_WHITESPACE
    COMMAND_ERROR_IS_FATAL ANY)
  set(executorch_DIR "${_et_root}/lib/cmake/executorch")
endif()
find_package(executorch CONFIG REQUIRED)
message(STATUS "ExecuTorch ${EXECUTORCH_BUILD_VERSION} from ${EXECUTORCH_RUNTIME_LIBRARY_DIR}")

add_executable(tinystories main.cpp)
target_link_libraries(tinystories PRIVATE executorch::runtime executorch::kernels_optimized)
# XNNPACK delegate, for .pte files exported with --backend xnnpack. It registers
# itself at load time; the imported target keeps the linker from dropping it.
if(TARGET executorch::backend_xnnpack)
  target_link_libraries(tinystories PRIVATE executorch::backend_xnnpack)
else()
  message(WARNING "executorch wheel has no XNNPACK backend; *_xnnpack.pte files will not load")
endif()
set_target_properties(tinystories PROPERTIES BUILD_RPATH "${EXECUTORCH_RUNTIME_LIBRARY_DIR}")
