# Cross-compile for aarch64 Linux (e.g. the KV260's Cortex-A53 running Ubuntu).
#
# Uses the conda-forge cross compiler, e.g.:
#   pixi exec -s gxx_linux-aarch64=13 -s sysroot_linux-aarch64=2.28 -- \
#     cmake -DCMAKE_TOOLCHAIN_FILE=cmake/aarch64-linux-toolchain.cmake ...
# whose activation sets CC/CXX. Falls back to the conda binary names otherwise.
set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR aarch64)

if(DEFINED ENV{CC})
  set(CMAKE_C_COMPILER "$ENV{CC}")
else()
  set(CMAKE_C_COMPILER aarch64-conda-linux-gnu-gcc)
endif()
if(DEFINED ENV{CXX})
  set(CMAKE_CXX_COMPILER "$ENV{CXX}")
else()
  set(CMAKE_CXX_COMPILER aarch64-conda-linux-gnu-g++)
endif()

# Build-time tools (python, flatc, ...) are host programs.
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
