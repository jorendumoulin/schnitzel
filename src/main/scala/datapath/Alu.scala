package datapath

import chisel3._
import chisel3.util.MuxLookup
import circt.stage.ChiselStage
import chisel3.util.Decoupled

/** Operation codes for [[AluPE]].
  *
  * 0-3 are the original integer ops and keep their encodings and their exact
  * behaviour; anything already programmed against them is unaffected. 4-6 were added
  * for the fused SwiGLU block, which needs an activation and a requantising multiply
  * that the plain ops cannot express.
  */
object AluOp {
  val add = 0
  val sub = 1
  val mul = 2 // raw product, no rescale (may overflow: that is the caller's business)
  val xor = 3
  val silu = 4 // activation, unary in A
  val mulShift = 5 // (A * B) >>> shift -- the requantising elementwise multiply
  val shiftRound = 6 // A >>> shift, round half up -- requantise an accumulator
  val width = 3 // bits needed to encode the above
}

/** One lane.
  *
  * `shift` is the number of fractional bits the fixed-point ops interpret their
  * operands with; it is ignored by 0-3. Signed ops read the lane as two's complement,
  * which is how the accumulators arriving from the tensor array are laid out.
  */
class AluPE(dataWidth: Int = 32) extends Module {
  val io = IO(new Bundle {
    val A = Input(UInt((dataWidth).W))
    val B = Input(UInt((dataWidth).W))
    val sel = Input(UInt(AluOp.width.W))
    val shift = Input(UInt(6.W))
    val C = Output(UInt((dataWidth).W))
  })

  private val a = io.A.asSInt
  private val b = io.B.asSInt

  // ---- SiLU -----------------------------------------------------------------
  // Hard-swish: y = x * clamp(x + 3, 0, 6) / 6, the standard piecewise-linear stand-in
  // for x*sigmoid(x) (MobileNetV3's h-swish). Sigmoid is within 5% of its limits at
  // |x| = 3, so clamping there and interpolating linearly tracks SiLU to 0.142 absolute
  // across [-10, 10] -- against 0.238 for the nearest power-of-two-slope variant, which
  // is why the /6 is worth a second multiply.
  //
  // The divide is a reciprocal multiply, not a divider: INV6 = floor(2^16 / 6), which
  // lands within 3 LSB of an exact /6. Everything here is integer, so a NumPy reference
  // reproduces it bit for bit -- see panko.hw_swiglu.silu_fixed, which is the golden the
  // bit-exact gate compares against.
  private val INV6 = 10922.S // floor(2^16 / 6)
  private val RECIP_SHIFT = 16
  private val one = (1.S << io.shift).asSInt // 1.0 in Q<shift>
  private val three = ((one << 1) + one).asSInt
  private val six = (three << 1).asSInt
  private val gateRaw = a +& three
  private val gate = Mux(gateRaw < 0.S, 0.S, Mux(gateRaw > six, six, gateRaw))
  private val siluProd = ((a * gate) >> io.shift).asSInt // Q<shift>
  private val silu = ((siluProd * INV6) >> RECIP_SHIFT).asSInt

  // ---- requantisation --------------------------------------------------------
  private val mulFull = a * b
  private val mulShifted = (mulFull >> io.shift).asSInt

  // A >>> shift, rounding half up. The +1/2 LSB is only added when there is a
  // fractional part to round, so shift = 0 is the identity rather than a +1.
  private val half = Mux(io.shift === 0.U, 0.S, (1.S << (io.shift - 1.U)).asSInt)
  private val rounded = ((a +& half) >> io.shift).asSInt

  io.C := MuxLookup(io.sel, 0.U)(
    Seq(
      AluOp.add.U -> (io.A + io.B),
      AluOp.sub.U -> (io.A - io.B),
      AluOp.mul.U -> (io.A * io.B),
      AluOp.xor.U -> (io.A ^ io.B),
      AluOp.silu.U -> silu.asUInt(dataWidth - 1, 0),
      AluOp.mulShift.U -> mulShifted.asUInt(dataWidth - 1, 0),
      AluOp.shiftRound.U -> rounded.asUInt(dataWidth - 1, 0)
    )
  )

}

class AluArray(numPEs: Int = 4, dataWidth: Int = 32) extends Module {
  val io = IO(new Bundle {
    val A_in = Flipped(Decoupled(Vec(numPEs, UInt(dataWidth.W))))
    val B_in = Flipped(Decoupled(Vec(numPEs, UInt(dataWidth.W))))
    val C_out = Decoupled(Vec(numPEs, UInt(dataWidth.W)))
    val sel = Input(UInt(AluOp.width.W))
    val shift = Input(UInt(6.W))
  })
  // A unary op has no second operand, so waiting for B would deadlock: the B streamer
  // is not even started for one. Unary ops fire on A alone.
  val unary = io.sel === AluOp.silu.U || io.sel === AluOp.shiftRound.U
  val canProcess = io.C_out.ready
  // Only consume an input when the other is also valid, so both fire together
  io.A_in.ready := canProcess && (unary || io.B_in.valid)
  io.B_in.ready := canProcess && io.A_in.valid && !unary
  io.C_out.valid := io.A_in.valid && (unary || io.B_in.valid)

  val pes = Seq.fill(numPEs)(Module(new AluPE(dataWidth)))
  for (i <- 0 until numPEs) {
    pes(i).io.sel := io.sel // Global control connected to every PE
    pes(i).io.shift := io.shift // Global control connected to every PE
    pes(i).io.A := io.A_in.bits(i) // Individual data A
    pes(i).io.B := io.B_in.bits(i) // Individual data B
    io.C_out.bits(i) := pes(i).io.C // Individual output C
  }
}
