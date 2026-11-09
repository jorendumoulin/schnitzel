package fpga

import chisel3._
import chisel3.util.{Cat, Fill, PopCount}

import axi.{AXIBundle, AXIConfig, AXIDemux, AxiToMem}
import cluster.SwiGluCluster
import config.{SystemConfig, MemoryConfig}
import core.DecoupledBusIO
import dma.PeerCrossbar
import top.GlobalBarrier
import trace.{TraceEvent, TraceLeafSpec, Tracer}

/** FPGA variant of [[top.SwiGluTop]], with one cluster, ready to drop into a Vivado block design:
  * one clock, an active-low reset and AXI ports with Xilinx's names.
  *
  * The CVA6 manager is dropped: a host takes its role through `s_axi`, from which it loads L3,
  * runs the cluster, serves its HTIF calls and reads the results.
  *
  *   - `m_axi_l3`: the cluster's wide AXI master. Its device addresses (0x0 .. 0x0FFF_FFFF: HTIF
  *     at 0x2000, program and data from 0x10000) land at `L3BASE` + address.
  *   - `m_axi_trace`: with `trace`, the hardware trace (see [[top.SwiGluTop]]), written to a buffer
  *     by a [[TraceWriter]]. Idle without.
  *   - `s_axi`: the host's port. The global barrier's manager side ([[top.GlobalBarrier]]) at 0x3000
  *     (a write is the manager's "go", reads are not answered, exactly as with CVA6), and these
  *     64-bit registers (32-bit accesses work too):
  *
  *     0x00  CTRL     rw  bit 0 RUN: 0 holds the cluster in reset (the state after reset), so the
  *                        host can load L3 first; 1 releases it and the cores boot at 0x10000.
  *     0x08  ID       ro  [31:0] 0x5357_0002, [63:32] {8'(M), 8'(N), 8'(K), 8'(lanes)}
  *     0x10  CYCLES   ro  cycles the cluster has run; restarts when RUN rises, holds when it falls
  *     0x18  L3BASE   rw  bus address of L3 (set it while RUN is 0)
  *     0x20  TRBASE   rw  bus address of the trace buffer
  *     0x28  TRACE    [31:0] rw: the buffer's size in lines (0: trace off); [63:32] ro: lines
  *                    written since RUN rose
  *     0x30  TRDROP   ro  lines dropped since RUN rose (FIFO or buffer full); a line holds 8 events
  *
  * After RUN falls, the trace's last, partly filled line is written out too.
  */
class SwiGluFpga(
    m: Int = 8,
    n: Int = 8,
    k: Int = 8,
    lanes: Int = 4,
    l1Bytes: Long = 0x1_0000L,
    trace: Boolean = false
) extends RawModule {

  val clk = IO(Input(Clock()))
  val aresetn = IO(Input(Bool()))

  // Same AXI shape the CVA6 master had, so GlobalBarrier is reused unchanged.
  private val hostCfg = AXIConfig()
  private val traceCfg = AXIConfig(dataWidth = 512, addrWidth = 64)

  private val reset = !aresetn
  private val run = withClockAndReset(clk, reset) { RegInit(false.B) }
  // RUN = 0 holds the cluster, its trace and the barrier in reset
  private val clusterReset = reset || !run

  val cluster = withClockAndReset(clk, clusterReset) {
    Module(new SwiGluCluster(m, n, k, lanes, l1Bytes, trace = trace))
  }
  cluster.io.hartBase := cluster.hartBase.U
  val s_axi = IO(Flipped(new XilinxAXI(hostCfg, 16)))
  val m_axi_l3 = IO(new XilinxAXI(cluster.io.axi.cfg, 64))
  val m_axi_trace = IO(new XilinxAXI(traceCfg))

  // the trace: the cluster's events, and the L3 port's stalls as the top's own leaf
  private val tracer = Option.when(trace)(withClockAndReset(clk, clusterReset) {
    def held(valid: Bool, ready: Bool): Bool = valid && !ready
    val stalls = PopCount(
      Seq(held(m_axi_l3.arvalid, m_axi_l3.arready), held(m_axi_l3.awvalid, m_axi_l3.awready),
          held(m_axi_l3.wvalid, m_axi_l3.wready))
    )
    Tracer(
      1,
      Seq(Seq("l3: requests wait for memory" -> stalls)),
      TraceEvent.topSlots,
      inputs = cluster.io.trace.get // the cluster is group 0: its ids need no tag
    )
  })

  withClockAndReset(clk, reset) {
    val l3Base = RegInit(0.U(64.W))
    val trBase = RegInit(0.U(64.W))
    val trCap = RegInit(0.U(32.W))
    val cycles = RegInit(0.U(64.W))
    val runRose = run && !RegNext(run, false.B)
    when(runRose) { cycles := 0.U }.elsewhen(run) { cycles := cycles + 1.U }

    // ---- the cluster's L3 master, at L3BASE ----
    XilinxAXI.attach(m_axi_l3, cluster.io.axi, isMaster = true)
    m_axi_l3.awaddr := l3Base + cluster.io.axi.aw.bits.addr(27, 0)
    m_axi_l3.araddr := l3Base + cluster.io.axi.ar.bits.addr(27, 0)
    // The cluster's masters mark their single-beat bursts FIXED, which by AXI means the same as
    // INCR; Xilinx SmartConnect rejects every FIXED burst with DECERR (PG247). Say INCR.
    m_axi_l3.awburst := 1.U
    m_axi_l3.arburst := 1.U

    // as in SwiGluTop with one cluster: the DMA's peer link has no other cluster to reach
    withReset(clusterReset) { PeerCrossbar(Seq(cluster.io.peer)) }

    // ---- the host's port: the barrier at 0x3000, the registers elsewhere ----
    val host = Wire(new AXIBundle(hostCfg))
    XilinxAXI.attach(s_axi, host, isMaster = false)
    val hostDemux = Module(new AXIDemux(hostCfg, 2, Seq((0x3000L, 0x1000L))))
    hostDemux.io.in <> host
    withReset(clusterReset) {
      val barrier = Module(new GlobalBarrier(hostCfg))
      barrier.io.csr <> cluster.io.csr
      barrier.io.axi <> hostDemux.io.outs(0)
    }

    // ---- the trace writer (without `trace`, it gets no events) ----
    val writer = Module(new TraceWriter(TraceEvent.topSlots, traceCfg))
    writer.io.in := tracer.map(_._1).getOrElse(0.U.asTypeOf(writer.io.in))
    writer.io.base := trBase
    writer.io.capacity := trCap
    writer.io.flush := !run
    writer.io.restart := runRose
    XilinxAXI.attach(m_axi_trace, writer.io.axi, isMaster = true)

    // ---- registers ----
    val regs = Wire(new DecoupledBusIO(hostCfg.addrWidth, hostCfg.dataWidth))
    AxiToMem(hostDemux.io.outs(1), regs)
    regs.req.ready := true.B
    val word = regs.req.bits.addr(5, 3)
    val id = Cat(m.U(8.W), n.U(8.W), k.U(8.W), lanes.U(8.W), 0x5357_0002L.U(32.W))
    val read = VecInit(Seq(run, id, cycles, l3Base, trBase, Cat(writer.io.lines, trCap), writer.io.dropped, 0.U))
    regs.rsp.valid := RegNext(regs.req.fire, false.B)
    regs.rsp.bits.data := RegNext(read(word))

    // a write changes the bytes it enables, so 32-bit accesses work too
    val mask = Cat(regs.req.bits.ben.asBools.reverse.map(Fill(8, _)))
    val wdata = (regs.req.bits.wdata & mask) | (read(word) & ~mask)
    def writes(at: Int): Bool = regs.req.fire && regs.req.bits.wen && word === (at / 8).U
    when(writes(0x00)) { run := wdata(0) }
    when(writes(0x18)) { l3Base := wdata }
    when(writes(0x20)) { trBase := wdata }
    when(writes(0x28)) { trCap := wdata(31, 0) }
  }

  def getConfig: SystemConfig = SystemConfig(
    MemoryConfig("L3", 0x2_0000_0000L, 0x2_0000_0000L),
    List(cluster.getConfig),
    tracer.map { case (_, spec) => cluster.traceSpec ++ spec }.getOrElse(Seq.empty)
  )
}

/** [[SwiGluFpga]] in a wrapper that only passes its ports through. Vivado's IP Integrator takes
  * the top of a module reference only as plain Verilog, and firtool writes this one as such; the
  * rest stays SystemVerilog.
  */
class SwiGluFpgaTop(
    m: Int = 8,
    n: Int = 8,
    k: Int = 8,
    lanes: Int = 4,
    l1Bytes: Long = 0x1_0000L,
    trace: Boolean = false
) extends RawModule {
  private val fpga = Module(new SwiGluFpga(m, n, k, lanes, l1Bytes, trace))
  val clk = IO(Input(Clock()))
  val aresetn = IO(Input(Bool()))
  val s_axi = IO(chiselTypeOf(fpga.s_axi))
  val m_axi_l3 = IO(chiselTypeOf(fpga.m_axi_l3))
  val m_axi_trace = IO(chiselTypeOf(fpga.m_axi_trace))
  fpga.clk := clk
  fpga.aresetn := aresetn
  fpga.s_axi <> s_axi
  m_axi_l3 <> fpga.m_axi_l3
  m_axi_trace <> fpga.m_axi_trace

  def getConfig: SystemConfig = fpga.getConfig
}
