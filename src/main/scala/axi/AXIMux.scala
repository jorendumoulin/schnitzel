package axi

import chisel3._
import chisel3.util.{Cat, RRArbiter, log2Ceil}

// Convenience constructor: derives outCfg by widening inCfg's idWidth by log2Ceil(numIns).
object AXIMux {
  def apply(cfg: AXIConfig, numIns: Int): AXIMux =
    new AXIMux(cfg, cfg.copy(idWidth = cfg.idWidth + log2Ceil(numIns)), numIns)

  /** Instantiate an AXIMux from a Seq of master bundles and one slave bundle,
    * taking their AXIConfigs and wiring both sides. The slave bundle's idWidth
    * must equal the masters' idWidth + log2Ceil(inputs.size).
    */
  def apply(inputs: Seq[AXIBundle], output: AXIBundle): AXIMux = {
    val mux = Module(new AXIMux(inputs.head.cfg, output.cfg, inputs.size))
    mux.io.ins <> VecInit(inputs)
    mux.io.out <> output
    mux
  }
}

// AXI Multiplexer: connects numIns master ports to one slave port.
//
// AR/AW channels: round-robin arbitration selects a master; the master index is prepended
// to the transaction ID before forwarding to the slave, making every in-flight ID globally
// unique across all masters. This allows the slave (and any downstream crossbar) to reorder
// responses freely.
//
// R/B channels: the upper ID bits identify which master originated the transaction; those
// bits are stripped before presenting the original ID back to the master. No FIFO needed.
//
// AW/W channels: only one write is in flight at a time (see below).
//
// inCfg  -- AXIConfig for the ins ports (master-facing, narrower ID)
// outCfg -- AXIConfig for the out port  (slave-facing,  wider ID)
//           outCfg.idWidth must equal inCfg.idWidth + log2Ceil(numIns)
class AXIMux(inCfg: AXIConfig, outCfg: AXIConfig, numIns: Int) extends Module {

  require(numIns >= 1, "numIns must be at least 1")
  require(
    outCfg.idWidth == inCfg.idWidth + log2Ceil(numIns),
    s"outCfg.idWidth (${outCfg.idWidth}) must equal inCfg.idWidth (${inCfg.idWidth}) + log2Ceil(numIns) (${log2Ceil(numIns)})"
  )

  val io = IO(new Bundle {
    val ins = Vec(numIns, Flipped(new AXIBundle(inCfg)));
    val out = new AXIBundle(outCfg);
  })

  val idxBits = log2Ceil(numIns)

  // AR channel: round-robin arbitration between masters, prepend master index to ID
  val arArb = Module(new RRArbiter(new ARChan(inCfg), numIns, initLastGrant = true))
  arArb.io.in <> io.ins.map(_.ar)
  io.out.ar <> arArb.io.out
  io.out.ar.bits.id := Cat(arArb.io.chosen, arArb.io.out.bits.id)

  // R channel: route response back to original master using upper ID bits (no FIFO needed)
  val rSel = io.out.r.bits.id >> inCfg.idWidth

  io.out.r.ready := false.B
  for (i <- 0 until numIns) {
    io.ins(i).r.valid := false.B
    io.ins(i).r.bits := io.out.r.bits
    io.ins(i).r.bits.id := io.out.r.bits.id(inCfg.idWidth - 1, 0)
  }
  when(io.out.r.valid) {
    io.ins(rSel).r.valid := true.B
    io.out.r.ready := io.ins(rSel).r.ready
  }

  // AW and W: one write at a time. A master owns both channels from when its AW is presented
  // (an AW stays valid and unchanged until taken) until its AW and its last W beat are through,
  // in either order: a slave may take W before AW, and W never waits for AWREADY.
  val busy = RegInit(false.B)
  val owner = RegInit(0.U(idxBits.W))
  val awDone = RegInit(false.B)
  val wDone = RegInit(false.B)

  val awArb = Module(new RRArbiter(new AWChan(inCfg), numIns, initLastGrant = true))
  for (i <- 0 until numIns) {
    val allowed = !awDone && (!busy || owner === i.U)
    awArb.io.in(i).valid := io.ins(i).aw.valid && allowed
    awArb.io.in(i).bits := io.ins(i).aw.bits
    io.ins(i).aw.ready := awArb.io.in(i).ready && allowed
  }
  io.out.aw <> awArb.io.out
  io.out.aw.bits.id := Cat(awArb.io.chosen, awArb.io.out.bits.id)

  val active = busy || awArb.io.out.valid
  val current = Mux(busy, owner, awArb.io.chosen)
  for (i <- 0 until numIns) { io.ins(i).w.ready := false.B }
  io.out.w.bits := io.ins(current).w.bits
  io.out.w.valid := active && !wDone && io.ins(current).w.valid
  io.ins(current).w.ready := active && !wDone && io.out.w.ready

  val awFinished = awDone || io.out.aw.fire
  val wFinished = wDone || (io.out.w.fire && io.out.w.bits.last)
  when(active) {
    busy := !(awFinished && wFinished)
    owner := current
    awDone := awFinished && !wFinished
    wDone := wFinished && !awFinished
  }

  // B channel: route response back to original master using upper ID bits (no FIFO needed)
  val bSel = io.out.b.bits.id >> inCfg.idWidth

  io.out.b.ready := false.B
  for (i <- 0 until numIns) {
    io.ins(i).b.valid := false.B
    io.ins(i).b.bits := io.out.b.bits
    io.ins(i).b.bits.id := io.out.b.bits.id(inCfg.idWidth - 1, 0)
  }
  when(io.out.b.valid) {
    io.ins(bSel).b.valid := true.B
    io.out.b.ready := io.ins(bSel).b.ready
  }

}
