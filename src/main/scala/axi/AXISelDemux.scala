package axi

import chisel3._
import chisel3.util.{RRArbiter, log2Ceil}

// AXI Demultiplexer routed by select inputs: one master port -> numOuts slave ports, a read
// going to port `arSel` and a write to port `awSel`, as they are when its AR or AW is
// presented.
//
// AR/AW: the master's ID is forwarded unchanged. Only one write is in flight at a time.
//
// W: the W channel carries no ID, so a write keeps its port from when its AW is presented
// until its AW and its last W beat are through, in either order: a slave may take W before
// AW, and W never waits for AWREADY.
//
// R/B: an RRArbiter per channel selects among the slave ports' valid responses; IDs are
// passed through unchanged.
//
// A select may change between transactions: the DMA drives both from its `target` register,
// which only changes while it has nothing in flight.
class AXISelDemux(cfg: AXIConfig, numOuts: Int) extends Module {
  require(numOuts >= 1, "numOuts must be at least 1")

  val idxBits = log2Ceil(numOuts)

  val io = IO(new Bundle {
    val in = Flipped(new AXIBundle(cfg));
    val outs = Vec(numOuts, new AXIBundle(cfg));
    val arSel = Input(UInt(idxBits.W))
    val awSel = Input(UInt(idxBits.W))
  })

  // the write in flight: its port, and whether its AW and its last W beat are through
  val busy = RegInit(false.B)
  val wSel = RegInit(0.U(idxBits.W))
  val awDone = RegInit(false.B)
  val wDone = RegInit(false.B)

  // -----------------------------------------------------------------------
  // Defaults: nothing valid / nothing ready
  // -----------------------------------------------------------------------
  for (i <- 0 until numOuts) {
    // Connect input through to output:
    io.outs(i).aw.bits := io.in.aw.bits
    io.outs(i).ar.bits := io.in.ar.bits
    io.outs(i).w.bits := io.in.w.bits

    // But deassert valid / ready
    io.outs(i).ar.valid := false.B
    io.outs(i).aw.valid := false.B
    io.outs(i).w.valid := false.B
    io.outs(i).r.ready := false.B
    io.outs(i).b.ready := false.B
  }
  io.in.ar.ready := false.B
  io.in.aw.ready := false.B
  io.in.w.ready := false.B

  // -----------------------------------------------------------------------
  // AR channel: route to the selected slave port
  // -----------------------------------------------------------------------
  io.outs(io.arSel).ar.valid := io.in.ar.valid
  io.in.ar.ready := io.outs(io.arSel).ar.ready

  // -----------------------------------------------------------------------
  // AW and W channels: to the port of the write in flight
  // -----------------------------------------------------------------------
  val active = busy || io.in.aw.valid
  val current = Mux(busy, wSel, io.awSel)
  io.outs(current).aw.valid := io.in.aw.valid && !awDone
  io.in.aw.ready := io.outs(current).aw.ready && !awDone
  io.outs(current).w.valid := io.in.w.valid && active && !wDone
  io.in.w.ready := io.outs(current).w.ready && active && !wDone

  val awFinished = awDone || io.in.aw.fire
  val wFinished = wDone || (io.in.w.fire && io.in.w.bits.last)
  when(active) {
    busy := !(awFinished && wFinished)
    wSel := current
    awDone := awFinished && !wFinished
    wDone := wFinished && !awFinished
  }

  // -----------------------------------------------------------------------
  // R and B channels: RRArbiter over slave responses; pass through ID unchanged
  // -----------------------------------------------------------------------
  val rArb = Module(new RRArbiter(new RChan(cfg), numOuts, initLastGrant = true))
  val bArb = Module(new RRArbiter(new BChan(cfg), numOuts, initLastGrant = true))
  for (i <- 0 until numOuts) {
    rArb.io.in(i) <> io.outs(i).r
    bArb.io.in(i) <> io.outs(i).b
  }
  io.in.r.valid := rArb.io.out.valid
  io.in.r.bits := rArb.io.out.bits
  rArb.io.out.ready := io.in.r.ready
  io.in.b.valid := bArb.io.out.valid
  io.in.b.bits := bArb.io.out.bits
  bArb.io.out.ready := io.in.b.ready
}
