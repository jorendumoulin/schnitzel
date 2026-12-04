package accelerator

import chisel3._
import chisel3.util.{Cat, log2Ceil}
import core.DecoupledBusIO
import streamer.{Streamer, AffineAguConfig, StreamerDir}
import csr.CsrIO
import csr.CsrInterface
import datapath.AluArray
import config.AcceleratorConfig

// ALU Accelerator: streamer <-> datapath <-> streamer
// Supports normal mode (C = f(A, B)) and readWrite mode (C = f(A, C_old)) for reductions
class AluAccelerator(addrWidth: Int, dataWidth: Int, lanes: Int = 4) extends Module {

  // Lane count is a constructor parameter so EmitVerilog can emit a wider or narrower
  // vector unit for the hardware sweep (goal 31), the same way TensorCore takes M,N,K.
  val parallelUnroll = lanes
  val numPorts = parallelUnroll

  // warning: using this to reinterpret the vec of values, results in the
  // opposite ordering of signals as they are presented here:
  // additionally, all signals here should be 32 bits.
  class CsrVals extends Bundle {
    val aStreamerConfig = new AffineAguConfig(1, Seq(parallelUnroll))
    val bStreamerConfig = new AffineAguConfig(1, Seq(parallelUnroll))
    val cStreamerConfig = new AffineAguConfig(2, Seq(parallelUnroll)) // 2 temporal dims for reduction
    val select = UInt(32.W)
    val shift = UInt(32.W) // fractional bits for the fixed-point ops (silu, mulShift)
    val mode = UInt(32.W) // 0 = normal (C writes only), 1 = readWrite (reduction/in-place)
    val spatialDimMask = UInt(32.W) // bit 0 enables spatial dim 0 on all three streamers
    // Bytes per output element: 4 for the INT32 the datapath computes in, 1 to pack the
    // low byte of every lane. A requantised operand is INT8 by construction, and without
    // packing it has to be narrowed by the scalar core afterwards -- which then dictates a
    // flat layout for a buffer the tensor array wants tiled, and forces a relayout inside
    // L1 that this cluster has no path for. Packing here removes that whole chain.
    val outBytes = UInt(32.W)
    def numRegs =
      aStreamerConfig.numRegs + bStreamerConfig.numRegs + cStreamerConfig.numRegs + 5
  }

  val io = IO(new Bundle {
    val aData = Vec(numPorts, new DecoupledBusIO(addrWidth, dataWidth));
    val bData = Vec(numPorts, new DecoupledBusIO(addrWidth, dataWidth));
    val cData = Vec(numPorts, new DecoupledBusIO(addrWidth, dataWidth));
    val csr = Flipped(new CsrIO)
  })

  val csrItf = Module(new CsrInterface((new CsrVals).numRegs, 0x900))
  csrItf.io.csr <> io.csr
  val csrVals = VecInit(csrItf.io.vals.reverse).asTypeOf(new CsrVals)
  dontTouch(csrVals)

  val aluArray = Module(new AluArray(parallelUnroll, dataWidth))
  val truncated_sel = csrVals.select.asTypeOf(UInt(datapath.AluOp.width.W))
  aluArray.io.sel := truncated_sel
  aluArray.io.shift := csrVals.shift.asTypeOf(UInt(6.W))
  // A unary op reads no B operand, so its streamer must stay parked.
  val unaryOp = truncated_sel === datapath.AluOp.silu.U || truncated_sel === datapath.AluOp.shiftRound.U

  val readWriteMode = csrVals.mode(0)

  val queueDepth = 3

  // A streamer: always reads from TCDM
  val aStreamer = Module(new Streamer(csrVals.aStreamerConfig, queueDepth, dataWidth));
  aStreamer.io.tcdmReqs <> io.aData
  aStreamer.io.config := csrVals.aStreamerConfig
  aStreamer.io.spatialDimMask := VecInit(Seq(csrVals.spatialDimMask(0)))
  aStreamer.io.start := csrItf.io.start
  aStreamer.io.writeData := DontCare
  aStreamer.io.dir := StreamerDir.read
  aStreamer.io.readData.valid <> aluArray.io.A_in.valid
  aStreamer.io.readData.ready <> aluArray.io.A_in.ready
  aluArray.io.A_in.bits := aStreamer.io.readData.bits.asTypeOf(Vec(parallelUnroll, UInt(dataWidth.W)))

  // B streamer: reads from TCDM, only active in normal mode. Its response queue survives
  // a launch, so starting it for an op that never drains it -- a unary pass, or a
  // read-modify-write taking its second operand from C -- would hand those stale beats to
  // the next binary op instead of its own first reads.
  val bStreamer = Module(new Streamer(csrVals.bStreamerConfig, queueDepth, dataWidth));
  bStreamer.io.tcdmReqs <> io.bData
  bStreamer.io.config := csrVals.bStreamerConfig
  bStreamer.io.start := csrItf.io.start && !readWriteMode && !unaryOp
  bStreamer.io.spatialDimMask := VecInit(Seq(csrVals.spatialDimMask(0)))
  bStreamer.io.writeData := DontCare
  bStreamer.io.dir := StreamerDir.read

  // C streamer: 2 temporal dims, supports write (normal) and readWrite (reduction)
  val cStreamer = Module(new Streamer(csrVals.cStreamerConfig, queueDepth, dataWidth));
  cStreamer.io.tcdmReqs <> io.cData
  cStreamer.io.config := csrVals.cStreamerConfig
  cStreamer.io.spatialDimMask := VecInit(Seq(csrVals.spatialDimMask(0)))
  cStreamer.io.start := csrItf.io.start

  // C streamer direction depends on mode. A unary op still only writes its result,
  // so it takes the plain write direction.
  when(readWriteMode && !unaryOp) {
    cStreamer.io.dir := StreamerDir.readWrite
  }.otherwise {
    cStreamer.io.dir := StreamerDir.write
  }

  // --- the write path, in two widths -------------------------------------------------
  // A full write is one beat on every TCDM port: numPorts * dataWidth bits. In INT32 that
  // is exactly what `lanes` results occupy, so each beat writes straight through. Packed to
  // INT8 a beat produces `lanes` bytes, which is a quarter of a write on the 8-lane build,
  // so results are gathered until a whole write is ready. The streamer is untouched either
  // way -- it always moves full words -- and the access pattern the compiler programs
  // already counts the narrower elements.
  private val writeBits = numPorts * dataWidth
  private val packedBeats = writeBits / (8 * parallelUnroll)
  require(
    packedBeats >= 1 && writeBits % (8 * parallelUnroll) == 0,
    s"packed INT8 writes need ${8 * parallelUnroll}b of results to divide a ${writeBits}b " +
      s"write; got lanes=$parallelUnroll, ports=$numPorts, dataWidth=$dataWidth"
  )

  private val packed = csrVals.outBytes === 1.U
  // Low byte of every lane, in lane order.
  private val narrowed = Cat(aluArray.io.C_out.bits.map(_(7, 0)).reverse)
  private val packBuf = RegInit(0.U(writeBits.W))
  private val packCount = RegInit(0.U(log2Ceil(packedBeats + 1).W))
  private val packLast = packCount === (packedBeats - 1).U
  // Newest results occupy the high end and shift down, so the first beat ends up lowest --
  // the order the consumer reads them in.
  private val packNext = if (packedBeats == 1) narrowed
                         else Cat(narrowed, packBuf(writeBits - 1, 8 * parallelUnroll))

  when(packed) {
    cStreamer.io.writeData.valid := aluArray.io.C_out.valid && packLast
    cStreamer.io.writeData.bits := packNext
    // Every beat is consumed; only the last one has to wait for the streamer.
    aluArray.io.C_out.ready := Mux(packLast, cStreamer.io.writeData.ready, true.B)
    when(aluArray.io.C_out.fire) {
      packBuf := packNext
      packCount := Mux(packLast, 0.U, packCount + 1.U)
    }
  }.otherwise {
    cStreamer.io.writeData.valid := aluArray.io.C_out.valid
    cStreamer.io.writeData.bits := aluArray.io.C_out.bits.asTypeOf(UInt((elemWidth * parallelUnroll).W))
    aluArray.io.C_out.ready := cStreamer.io.writeData.ready
    packCount := 0.U
  }

  // ALU B_in: from B streamer (normal) or C streamer readData (readWrite)
  val cReadVec = cStreamer.io.readData.bits.asTypeOf(Vec(parallelUnroll, UInt(dataWidth.W)))
  when(unaryOp) {
    // Unary: the array fires on A alone, both other read paths stay parked.
    aluArray.io.B_in.valid := true.B
    aluArray.io.B_in.bits := VecInit(Seq.fill(parallelUnroll)(0.U(dataWidth.W)))
    bStreamer.io.readData.ready := false.B
    cStreamer.io.readData.ready := false.B
  }.elsewhen(readWriteMode) {
    aluArray.io.B_in.valid := cStreamer.io.readData.valid
    aluArray.io.B_in.bits := cReadVec
    cStreamer.io.readData.ready := aluArray.io.B_in.ready
    bStreamer.io.readData.ready := false.B
  }.otherwise {
    aluArray.io.B_in.valid := bStreamer.io.readData.valid
    aluArray.io.B_in.bits := bStreamer.io.readData.bits.asTypeOf(Vec(parallelUnroll, UInt(dataWidth.W)))
    bStreamer.io.readData.ready := aluArray.io.B_in.ready
    cStreamer.io.readData.ready := false.B
  }

  csrItf.io.done := cStreamer.io.done

  /** TCDM ports, in the order the interconnect expects -- mirrors TensorCore.ports. */
  def ports = io.aData ++ io.bData ++ io.cData

  def getConfig = AcceleratorConfig(
    "alu",
    Map(
      "lanes" -> ujson.Num(parallelUnroll),
      "elem_bits" -> ujson.Num(elemWidth),
      "out_bytes_modes" -> ujson.Str("4,1"),
      "ops" -> ujson.Str("add,sub,mul,xor,silu,mulShift,shiftRound,requantI8"),
      "a" -> aStreamer.getConfig,
      "b" -> bStreamer.getConfig,
      "c" -> cStreamer.getConfig
    )
  )
  // def getConfig: AcceleratorWrapper = AluWrapper: AcceleratorWrapper
}

object AluAccelerator {
  def apply(addrWidth: Int, dataWidth: Int, lanes: Int = 4): AluAccelerator =
    Module(new AluAccelerator(addrWidth, dataWidth, lanes))
}
