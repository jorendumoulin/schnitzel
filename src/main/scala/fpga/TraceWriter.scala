package fpga

import chisel3._
import chisel3.util.{log2Ceil, Cat, PopCount, Queue, Valid}

import axi.{AXIBundle, AXIConfig}
import trace.TraceEvent

/** Writes a trace stream (a [[trace.Tracer]]'s output: up to `slots` events per cycle, in the low
  * slots) into a buffer in memory over AXI, for when there is no simulator to take it.
  *
  * The events are packed a line (one AXI beat) at a time, so a line holds `dataWidth / 64`
  * events; `flush` writes out a partly filled line, zero-padded. The lines wait in a FIFO of
  * `depth` lines, in block RAM, and go to `base`, `base` + one line, ... up to `capacity` lines.
  * Nothing here ever stalls the traced hardware: lines that find the FIFO full or the buffer used
  * up (all of them with `capacity` 0) are dropped and counted. `restart` starts a new trace at
  * `base`.
  */
class TraceWriter(slots: Int, axiCfg: AXIConfig, depth: Int = 512) extends Module {
  private val perLine = axiCfg.dataWidth / TraceEvent.width
  require(slots <= perLine, s"$slots trace slots, a line holds $perLine events")

  val io = IO(new Bundle {
    val in = Input(Vec(slots, Valid(UInt(TraceEvent.width.W))))
    val axi = new AXIBundle(axiCfg)
    val base = Input(UInt(axiCfg.addrWidth.W))
    val capacity = Input(UInt(32.W))
    val flush = Input(Bool())
    val restart = Input(Bool())
    /** lines written (their write responses) and dropped since the last restart */
    val lines = Output(UInt(32.W))
    val dropped = Output(UInt(32.W))
  })

  // ---- packing: up to perLine - 1 events held, the cycle's new ones behind them ----
  // registered first, so the source's logic does not reach the packing
  private val valid = RegNext(VecInit(io.in.map(_.valid)), VecInit(Seq.fill(slots)(false.B)))
  private val events = RegNext(VecInit(io.in.map(_.bits)))
  private val held = Reg(Vec(perLine - 1, UInt(TraceEvent.width.W)))
  private val count = RegInit(0.U(log2Ceil(perLine).W))
  private val next = Wire(Vec(perLine - 1 + slots, UInt(TraceEvent.width.W)))
  next := DontCare
  for (i <- held.indices) next(i) := held(i)
  for (i <- 0 until slots) when(valid(i)) { next(count +& i.U) := events(i) }
  private val total = count +& PopCount(valid)
  private val full = total >= perLine.U
  private val flushNow = io.flush && count =/= 0.U
  private val line = Cat((0 until perLine).reverse.map(i => Mux(full || i.U < total, next(i), 0.U)))

  when(io.restart || flushNow) {
    count := 0.U
  }.elsewhen(full) {
    for (i <- held.indices if i + perLine < next.size) held(i) := next(i + perLine)
    count := total - perLine.U
  }.otherwise {
    for (i <- held.indices) held(i) := next(i)
    count := total
  }

  // ---- the FIFO, and the writes ----
  // A line is dropped when the FIFO is full or the buffer has no room left for it.
  private val fifo = Module(new Queue(UInt(axiCfg.dataWidth.W), depth, useSyncReadMem = true))
  private val queued = RegInit(0.U(32.W)) // lines taken since the restart
  private val issued = RegInit(0.U(32.W)) // lines sent
  private val lines = RegInit(0.U(32.W)) // lines written
  private val dropped = RegInit(0.U(32.W))
  private val lineDone = full || flushNow
  fifo.io.enq.valid := lineDone && queued < io.capacity
  fifo.io.enq.bits := line

  // A line leaves the FIFO once both its address and its data are taken, which may happen in
  // different cycles.
  private val awDone = RegInit(false.B)
  private val wDone = RegInit(false.B)
  io.axi.aw.valid := fifo.io.deq.valid && !awDone
  io.axi.aw.bits := 0.U.asTypeOf(io.axi.aw.bits)
  io.axi.aw.bits.addr := io.base + (issued << log2Ceil(axiCfg.dataWidth / 8))
  io.axi.aw.bits.size := log2Ceil(axiCfg.dataWidth / 8).U
  io.axi.aw.bits.burst := 1.U // INCR
  io.axi.aw.bits.cache := 3.U // bufferable, modifiable
  io.axi.w.valid := fifo.io.deq.valid && !wDone
  io.axi.w.bits := 0.U.asTypeOf(io.axi.w.bits)
  io.axi.w.bits.data := fifo.io.deq.bits
  io.axi.w.bits.strb := ~0.U(axiCfg.strbWidth.W)
  io.axi.w.bits.last := true.B
  io.axi.b.ready := true.B
  io.axi.ar.valid := false.B
  io.axi.ar.bits := DontCare
  io.axi.r.ready := true.B

  private val awTaken = awDone || io.axi.aw.fire
  private val wTaken = wDone || io.axi.w.fire
  fifo.io.deq.ready := awTaken && wTaken
  awDone := awTaken && !fifo.io.deq.fire
  wDone := wTaken && !fifo.io.deq.fire

  when(io.restart) {
    queued := 0.U; issued := 0.U; lines := 0.U; dropped := 0.U
  }.otherwise {
    when(fifo.io.enq.fire) { queued := queued + 1.U }
    when(lineDone && !fifo.io.enq.fire) { dropped := dropped + 1.U }
    when(fifo.io.deq.fire) { issued := issued + 1.U }
    when(io.axi.b.fire) { lines := lines + 1.U }
  }
  io.lines := lines
  io.dropped := dropped
}
