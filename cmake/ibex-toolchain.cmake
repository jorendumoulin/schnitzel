set(CMAKE_SYSTEM_NAME Generic)
set(CMAKE_SYSTEM_PROCESSOR riscv32)

# Do not check compiler, it only works with custom sw runtime
set(CMAKE_TRY_COMPILE_TARGET_TYPE STATIC_LIBRARY)

# Take clang from the same environment as the rest of the LLVM tools, falling back to the
# system one. mlir-translate and clang must agree on the IR they exchange: the environment
# ships LLVM 21, and a system clang several releases older rejects attributes it emits
# (`captures(none)`, LLVM 20+) with a bare syntax error pointing at a declaration line.
find_program(SNAX_CLANG   NAMES clang   PATHS ENV CONDA_PREFIX PATH_SUFFIXES bin)
find_program(SNAX_CLANGXX NAMES clang++ PATHS ENV CONDA_PREFIX PATH_SUFFIXES bin)
if(NOT SNAX_CLANG)
  set(SNAX_CLANG /usr/bin/clang)
  set(SNAX_CLANGXX /usr/bin/clang++)
endif()

set(CMAKE_ASM_COMPILER ${SNAX_CLANG})
set(CMAKE_C_COMPILER ${SNAX_CLANG})
set(CMAKE_CXX_COMPILER ${SNAX_CLANGXX})

set(DEFAULT_COMPILE_FLAGS
  "-O2 -flto --target=riscv32-unkown-elf -march=rv32imc -mabi=ilp32 -fno-builtin-printf"
)

set(CMAKE_ASM_FLAGS ${DEFAULT_COMPILE_FLAGS})
set(CMAKE_C_FLAGS ${DEFAULT_COMPILE_FLAGS})
set(CMAKE_CXX_FLAGS ${DEFAULT_COMPILE_FLAGS})

# Make sure to use the same linker as clang, important for LTO.
find_program(SNAX_LLD NAMES ld.lld PATHS ENV CONDA_PREFIX PATH_SUFFIXES bin)
if(SNAX_LLD)
  set(SNAX_LINKER_FLAGS "--ld-path=${SNAX_LLD}")
else()
  set(SNAX_LINKER_FLAGS "-fuse-ld=lld")
endif()
set(CMAKE_EXE_LINKER_FLAGS "${DEFAULT_COMPILE_FLAGS} ${SNAX_LINKER_FLAGS}" CACHE STRING "" FORCE)
