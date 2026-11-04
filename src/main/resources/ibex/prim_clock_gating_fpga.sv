// Dummy clock gating module that just connects the clock through.
// This is helpful for FPGA synthesis,
//   since an extra clock buffer adds too much latency and causes synthesis warnings.
module prim_clock_gating (
  input        clk_i,
  input        en_i,
  input        test_en_i,
  output logic clk_o
);
  assign clk_o = clk_i;
endmodule
