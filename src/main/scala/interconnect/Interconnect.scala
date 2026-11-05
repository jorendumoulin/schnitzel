package interconnect

import chisel3._
import core.DecoupledBusIO
import chisel3.util.{isPow2, log2Ceil, log2Up}
import chisel3.util.RRArbiter
import chisel3.util.MemoryReadWritePort
import core.BusReq

case class PortGroup(ports: Int, accessGranularity: Int)

case class SparseConfig(groups: Seq[PortGroup]) {
  require(groups.forall(g => isPow2(g.accessGranularity)))

  val numInputs: Int = groups.map(_.ports).sum

  // For each input, the group it belongs to and its index within that group.
  private val input_info = groups.flatMap(g => (0 until g.ports).map(j => (g, j)))

  // Convenience getters
  private def accessGranularity(in: Int): Int = input_info(in)._1.accessGranularity
  private def firstBank(in: Int): Int = input_info(in)._2 % accessGranularity(in)

  // Whether input is connected to bank.
  def reaches(in: Int, bank: Int): Boolean = bank % accessGranularity(in) == firstBank(in)
  def reaches(in: Int, bank: UInt): Bool = bank % accessGranularity(in).U === firstBank(in).U

  // The position of bank in the banks `in` reaches.
  def position(in: Int, bank: UInt): UInt = bank >> log2Ceil(accessGranularity(in))
}

object SparseConfig {
  def dense(numInputs: Int): SparseConfig = SparseConfig(Seq(PortGroup(numInputs, accessGranularity = 1)))
}

class Interconnect(
    numInp: Int,
    numOut: Int,
    addrWidth: Int,
    dataWidth: Int,
    config: SparseConfig
) extends Module {
  // default to dense
  def this(numInp: Int, numOut: Int, addrWidth: Int, dataWidth: Int) =
    this(numInp, numOut, addrWidth, dataWidth, SparseConfig.dense(numInp))

  // config checks and derived values
  require(config.numInputs == numInp)
  require(config.groups.forall(numOut % _.accessGranularity == 0))

  private val input_to_banks = (0 until numInp).map(i => (0 until numOut).filter(config.reaches(i, _)))
  private val bank_to_inputs = (0 until numOut).map(b => (0 until numInp).filter(config.reaches(_, b)))

  val io = IO(new Bundle {
    val ins = Vec(numInp, Flipped(new DecoupledBusIO(addrWidth, dataWidth)))
    val outs = Vec(numOut, new DecoupledBusIO(addrWidth, dataWidth))
  })

  // Bank selection
  // Address construction:
  // [bank addr | bank offset | byte offset]
  val byteOffsetWidth = log2Up(dataWidth / 8)
  val bankSelectWidth = log2Up(numOut)
  val bankSelect = VecInit(io.ins.map { in =>
    in.req.bits.addr(bankSelectWidth + byteOffsetWidth - 1, byteOffsetWidth)
  })

  // === Forward Request Routing (tcdm -> bank) ===
  val arbiters = bank_to_inputs.map(u => Module(new RRArbiter(new BusReq(addrWidth, dataWidth), u.size, initLastGrant = true)))

  // Connect relevant ready signal based on bank selection
  io.ins.zipWithIndex.foreach { case (io_in, i) =>
    val inReach = config.reaches(i, bankSelect(i))
    val readies = VecInit(input_to_banks(i).map(b => arbiters(b).io.in(bank_to_inputs(b).indexOf(i)).ready))
    io_in.req.ready := readies(config.position(i, bankSelect(i))) && inReach
    assert(!io_in.req.valid || inReach, cf"interconnect input $i addressed bank ${bankSelect(i)}, out of its reach")
  }

  arbiters.zip(bank_to_inputs).zipWithIndex.foreach { case ((arbiter, u), out) =>
    // Only valid when the bank selection matches
    arbiter.io.in.zip(u).foreach { case (in, i) =>
      in.bits <> io.ins(i).req.bits
      in.valid := io.ins(i).req.valid && (bankSelect(i) === out.U)
    }
    // Connect to the memory output ports.
    arbiter.io.out <> io.outs(out).req
  }

  // === Response Routing ===

  // response arbitration is a simple mux based on bank selection in previous cycle
  // this assumes that the memory banks have a fixed 1-cycle latency
  val prevBankSelect = RegNext(bankSelect)
  val prevReqFire = RegNext(VecInit(io.ins.map(_.req.fire)), VecInit(Seq.fill(numInp)(false.B)))

  for (in <- 0 until numInp) {
    val from = config.position(in, prevBankSelect(in))
    io.ins(in).rsp.bits := VecInit(input_to_banks(in).map(io.outs(_).rsp.bits))(from)
    io.ins(in).rsp.valid := prevReqFire(in) && VecInit(input_to_banks(in).map(io.outs(_).rsp.valid))(from)
  }

  // We should always be ready for bank response
  io.outs.foreach(_.rsp.ready := true.B)

}

object Interconnect {

  /** Instantiate an Interconnect, wire its inputs from `inputs`, and wire its
    * outputs to a set of 1-cycle-latency SRAM read/write ports. Address and
    * data widths are derived from the input bundles; bank count comes from the
    * number of SRAM ports.
    */
  def apply[T <: Data](inputs: Seq[DecoupledBusIO], outputs: Seq[MemoryReadWritePort[T]]): Interconnect =
    apply(inputs, outputs, SparseConfig.dense(inputs.size))

  /** As above, with the banks each input reaches in `config`. */
  def apply[T <: Data](
      inputs: Seq[DecoupledBusIO],
      outputs: Seq[MemoryReadWritePort[T]],
      config: SparseConfig
  ): Interconnect = {
    val numInp = inputs.size
    val numOut = outputs.size
    val addrWidth = inputs.head.req.bits.addr.getWidth
    val dataWidth = inputs.head.req.bits.wdata.getWidth

    val interconnect = Module(new Interconnect(numInp, numOut, addrWidth, dataWidth, config))

    interconnect.io.ins <> VecInit(inputs)

    interconnect.io.outs.zip(outputs).foreach { case (out, port) =>
      port.enable := out.req.valid
      port.address := out.req.bits.addr(addrWidth - 1, log2Up(numOut) + log2Up(dataWidth / 8))
      port.isWrite := out.req.bits.wen
      port.mask.foreach { _ := out.req.bits.ben.asBools }
      port.writeData := out.req.bits.wdata.asTypeOf(port.writeData)
      out.rsp.bits.data := port.readData.asUInt
      out.req.ready := true.B
      out.rsp.valid := RegNext(out.req.fire, false.B)
    }

    interconnect
  }
}
