cmake_minimum_required(VERSION 3.20)
project(alu_elt_app LANGUAGES CXX)

set(ROOT "${CMAKE_CURRENT_SOURCE_DIR}/../../..")
include(${ROOT}/cmake/mlir_source.cmake)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

set(AE_ROWS 8 CACHE STRING "rows")
set(AE_COLS 32 CACHE STRING "cols")
set(AE_I8_OUT 0 CACHE STRING "1 when the generated function returns INT8")
set(AE_UNARY 0 CACHE STRING "1 for a one-operand pass")
set(ALU_MLIR "" CACHE FILEPATH "elementwise MLIR to compile onto the vector unit")

if(NOT ALU_MLIR)
    message(FATAL_ERROR "ALU_MLIR must point at the elementwise MLIR to compile")
endif()

find_package(Runtime REQUIRED)

add_executable(alu_elt alu_elt.cpp)
target_compile_definitions(alu_elt PRIVATE AE_ROWS=${AE_ROWS} AE_COLS=${AE_COLS} AE_UNARY=${AE_UNARY} AE_I8_OUT=${AE_I8_OUT})
target_link_libraries(alu_elt PRIVATE Runtime::device_runtime)

target_add_mlir_source(alu_elt ${ALU_MLIR} CONFIG "${ROOT}/generated/config.json")
