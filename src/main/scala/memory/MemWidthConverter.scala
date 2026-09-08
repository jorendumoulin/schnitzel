package memory

import chisel3._
import core.DecoupledBusIO
import chisel3.util.{Queue, log2Ceil}
import chisel3.simulator.PeekPokeAPI.TestableData

class MemWidthConverter(addrWidth: Int, dataWidthIn: Int, dataWidthOut: Int, maxInFlight: Int = 4)
    extends Module {

  val io = IO(new Bundle {
    val in = Flipped(new DecoupledBusIO(addrWidth, dataWidthIn));
    val out = new DecoupledBusIO(addrWidth, dataWidthOut);
  })

  // By default, bulk connect everything and overwrite later
  io.in <> io.out

  // Calculate conversion ratios
  assert(dataWidthOut >= dataWidthIn, "only up-conversion is supported")
  assert(dataWidthOut % dataWidthIn == 0)
  val upConversion = dataWidthOut / dataWidthIn
  val upConversionBits = log2Ceil(upConversion)
  assert(math.pow(2, upConversionBits) == upConversion)

  if (dataWidthOut > dataWidthIn) {

    // Send wdata to every part
    io.out.req.bits.wdata := VecInit(Seq.fill(upConversion)(io.in.req.bits.wdata)).asUInt

    // Align strobe with address
    val byteBits = log2Ceil(dataWidthIn / 8)
    val laneSel = io.in.req.bits.addr(upConversionBits + byteBits - 1, byteBits)
    io.out.req.bits.ben := (io.in.req.bits.ben.asUInt << (laneSel * (dataWidthIn / 8).U))

    // Take correct response based on previous request address
    // Multiple requests can be in flight at once, so we need a queue.
    val laneQueue = Module(new Queue(UInt(upConversionBits.W), maxInFlight))
    laneQueue.io.enq.bits := laneSel
    laneQueue.io.enq.valid := io.in.req.valid && io.out.req.ready
    laneQueue.io.deq.ready := io.in.rsp.fire

    io.out.req.valid := io.in.req.valid && laneQueue.io.enq.ready
    io.in.req.ready := io.out.req.ready && laneQueue.io.enq.ready

    val outLanes = io.out.rsp.bits.data.asTypeOf(Vec(upConversion, io.in.rsp.bits.data.cloneType))
    io.in.rsp.bits.data := outLanes(laneQueue.io.deq.bits)

    when(io.in.rsp.valid) {
      assert(laneQueue.io.deq.valid, "response arrived with no request in flight")
    }
  }

}
