package axi

import chisel3._
import chisel3.util.{Cat, log2Ceil}
import core.DecoupledBusIO

class DecoupledIOToAXI(axiConfig: AXIConfig) extends Module {
  val io = IO(new Bundle {
    val bus = Flipped(new DecoupledBusIO(axiConfig.addrWidth, axiConfig.dataWidth));
    val axi = new AXIBundle(axiConfig);
  })


  // state management
  val addrAlignment: Int = log2Ceil(axiConfig.dataWidth / 8);
  val alignedAddr = Cat(io.bus.req.bits.addr(axiConfig.addrWidth - 1, addrAlignment), 0.U(addrAlignment.W))
  val isWrite = io.bus.req.bits.wen

  val awDone = RegInit(false.B)
  val wDone = RegInit(false.B)

  val awAccepted = awDone || io.axi.aw.fire
  val wAccepted = wDone || io.axi.w.fire

  when(io.bus.req.fire) {
    awDone := false.B
    wDone := false.B
  }.otherwise {
    when(io.axi.aw.fire) { awDone := true.B }
    when(io.axi.w.fire) { wDone := true.B }
  }

  // bus side
  io.bus.req.ready := Mux(isWrite, awAccepted && wAccepted, io.axi.ar.ready)
  io.bus.rsp.valid := io.axi.r.valid || io.axi.b.valid
  io.bus.rsp.bits.data := io.axi.r.bits.data

  // AW channel
  io.axi.aw.bits.id := 0.U;
  io.axi.aw.bits.addr := alignedAddr;
  io.axi.aw.bits.len := 0.U;
  io.axi.aw.bits.size := log2Ceil(axiConfig.dataWidth / 8).U; // bytes per beat
  io.axi.aw.bits.burst := 0.U;
  io.axi.aw.bits.lock := 0.U;
  io.axi.aw.bits.cache := 0.U;
  io.axi.aw.bits.prot := 0.U;
  io.axi.aw.bits.qos := 0.U;
  io.axi.aw.bits.region := 0.U;
  io.axi.aw.bits.user := 0.U;
  io.axi.aw.valid := io.bus.req.valid && isWrite && !awDone

  // W channel
  io.axi.w.valid := io.bus.req.valid && isWrite && !wDone
  io.axi.w.bits.data := io.bus.req.bits.wdata;
  io.axi.w.bits.strb := io.bus.req.bits.ben;
  io.axi.w.bits.last := true.B;
  io.axi.w.bits.user := 0.U;

  // B channel
  io.axi.b.ready := io.bus.rsp.ready && !io.axi.r.valid

  // AR channel
  io.axi.ar.valid := io.bus.req.valid && !isWrite
  io.axi.ar.bits.id := 0.U;
  io.axi.ar.bits.addr := alignedAddr;
  io.axi.ar.bits.len := 0.U; // single-beat burst
  io.axi.ar.bits.size := log2Ceil(axiConfig.dataWidth / 8).U;
  io.axi.ar.bits.burst := 0.U;
  io.axi.ar.bits.lock := 0.U;
  io.axi.ar.bits.cache := 0.U;
  io.axi.ar.bits.prot := 0.U;
  io.axi.ar.bits.qos := 0.U;
  io.axi.ar.bits.region := 0.U;
  io.axi.ar.bits.user := 0.U;

  // R channel
  io.axi.r.ready := io.bus.rsp.ready
}
