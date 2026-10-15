package dma

import chisel3._
import axi.AXIConfig
import core.DecoupledBusIO
import axi.AXIBundle
import streamer.Streamer
import streamer.AffineAguConfig
import streamer.AffineAgu
import axi.DecoupledIOToAXI
import csr.CsrIO
import csr.CsrInterface
import streamer.StreamerDir
import chisel3.util.log2Up
import ujson.Obj
import config.AcceleratorConfig

object DmaDir extends ChiselEnum { val readAxi, writeAxi = Value; }

// DMA instantiates streamer <-> AXI bus
class Dma(dataWidth: Int, axiConfig: AXIConfig) extends Module {
  // Calculate number of tcdm ports to match axi bandwidth
  val numPorts = axiConfig.dataWidth / dataWidth;

  // use spatial dims of size 2 until reaching the required number of ports
  val numSpatialDims = log2Up(numPorts)
  assert(math.pow(2, numSpatialDims) == numPorts, "Number of DMA ports should be a power of 2")

  class CsrVals extends Bundle {
    val streamerConfig = new AffineAguConfig(4, Seq.fill(numSpatialDims)(2)) // fetches 16 elements
    val axiStreamerConfig = new AffineAguConfig(4, Seq()) // Writes 16x32b (512b) elements in one go ~ wide AXI
    val dir = UInt(32.W)
    val numRegs = streamerConfig.numRegs + axiStreamerConfig.numRegs + 1
  }

  val io = IO(new Bundle {
    val data = Vec(numPorts, new DecoupledBusIO(axiConfig.addrWidth, dataWidth));
    val axi = new AXIBundle(axiConfig)
    val csr = Flipped(new CsrIO)
  })

  val csrItf = Module(new CsrInterface((new CsrVals).numRegs, 0x900))
  csrItf.io.csr <> io.csr
  val csrVals = VecInit(csrItf.io.vals.reverse).asTypeOf(new CsrVals)
  dontTouch(csrVals)
  val dir = csrVals.dir(0).asTypeOf(DmaDir())

  // Use streamer for tcdm requests
  // Set the streamer depth do the number of ports, to allow us to do any transpose-like operation at full throughput.
  val streamer = Module(new Streamer(csrVals.streamerConfig, numPorts, dataWidth));
  streamer.io.tcdmReqs <> io.data
  streamer.io.config := csrVals.streamerConfig
  streamer.io.spatialDimMask := VecInit(Seq.fill(csrVals.streamerConfig.spatialDimSizes.length)(true.B))
  streamer.io.start := csrItf.io.start

  // Use affine agu for AXI address generation
  val axiAgu = Module(new AffineAgu(csrVals.axiStreamerConfig))
  axiAgu.io.config := csrVals.axiStreamerConfig;
  axiAgu.io.start := csrItf.io.start;

  val memToAxi = Module(new DecoupledIOToAXI(axiConfig));
  io.axi <> memToAxi.io.axi
  // streamer -> axi
  //
  memToAxi.io.bus.req.bits.ben := VecInit(Seq.fill(axiConfig.strbWidth)(true.B)).asUInt
  memToAxi.io.bus.req.bits.addr := axiAgu.io.addrs.bits.addrs(0)
  memToAxi.io.bus.req.bits.wen := dir === DmaDir.writeAxi
  when(dir === DmaDir.writeAxi) { // writeAxi, readTcdm
    memToAxi.io.bus.req.bits.wen := true.B
    memToAxi.io.bus.req.valid := axiAgu.io.addrs.valid && streamer.io.readData.valid
    memToAxi.io.bus.req.bits.wdata := streamer.io.readData.bits
    axiAgu.io.addrs.ready := memToAxi.io.bus.req.ready && streamer.io.readData.valid
    streamer.io.readData.ready := memToAxi.io.bus.req.ready && axiAgu.io.addrs.valid
  }.otherwise { // readAxi, writeTcdm
    memToAxi.io.bus.req.bits.wen := false.B
    memToAxi.io.bus.req.valid := axiAgu.io.addrs.valid
    memToAxi.io.bus.req.bits.wdata := DontCare
    axiAgu.io.addrs.ready := memToAxi.io.bus.req.ready
    streamer.io.readData.ready := false.B;
    // streamer.io.read.ready := memToAxi.io.bus.req.fire
  }

  // axi -> streamer
  when(dir === DmaDir.writeAxi) {
    memToAxi.io.bus.rsp.ready := true.B;
    streamer.io.writeData.valid := false.B;
    streamer.io.writeData.bits := DontCare
    streamer.io.dir := StreamerDir.read
  }.otherwise {
    memToAxi.io.bus.rsp.ready := streamer.io.writeData.ready
    streamer.io.writeData.valid := memToAxi.io.bus.rsp.valid
    streamer.io.writeData.bits := memToAxi.io.bus.rsp.bits.data
    streamer.io.dir := StreamerDir.write
  }

  // only report done when writes have actually finished
  val writesInFlight = RegInit(0.U(8.W))
  writesInFlight := writesInFlight + io.axi.aw.fire.asUInt - io.axi.b.fire.asUInt
  csrItf.io.done := axiAgu.io.done && streamer.io.done && writesInFlight === 0.U

  def getConfig = AcceleratorConfig(
    "dma",
    Map(
      "tcdm" -> streamer.getConfig,
      "axi" -> (csrVals.axiStreamerConfig.getConfig ++ Map(
        "access_width" -> ujson.Num(axiConfig.dataWidth)
      ))
    )
  )

}

object Dma {
  def apply(dataWidth: Int, axiConfig: AXIConfig): Dma =
    Module(new Dma(dataWidth, axiConfig))
}
