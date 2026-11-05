package streamer

import chisel3._
import chisel3.util.{Decoupled}

/** Configuration parameters for the Affine Address Generation Unit (AGU). * Defines the iteration space and memory
  * layout for both temporal (time-multiplexed) and spatial (parallel) address calculations.
  * @param nTemporalDims
  *   Number of nested loops for temporal address generation.
  * @param spatialDimSizes
  *   A sequence representing the sizes of each spatial dimension.
  * @param addressWidth
  *   bitwidth of addresses.
  */
class AffineAguConfig(val nTemporalDims: Int, val spatialDimSizes: Seq[Int], val addrWidth: Int = 32) extends Bundle {

  /** The starting memory address for the affine sequence. */
  val baseAddr = UInt(addrWidth.W)

  /** The step size for each temporal dimension. */
  val temporalStrides = Vec(nTemporalDims, UInt(addrWidth.W))

  /** The loop bounds (maximum iterations) for each temporal dimension. */
  val temporalBounds = Vec(nTemporalDims, UInt(addrWidth.W))

  /** The step size for each spatial dimension in the output vector. */
  val spatialStrides = Vec(spatialDimSizes.length, UInt(addrWidth.W))

  /** Calculates the total number of 32-bit words required for this config. Useful for memory-mapping and CSR offset
    * calculations.
    */
  def numRegs: Int = {
    1 + (nTemporalDims * 2) + spatialDimSizes.length
  }

  /** Calculates the number of ports (= nb spatial addresses) for this config. */
  def numPorts: Int = spatialDimSizes.fold(1)(_ * _)

  def getConfig = Map(
    "temporal_dims" -> ujson.Num(nTemporalDims),
    "spatial_dims" -> ujson.Arr.from(spatialDimSizes.map(ujson.Num(_)))
  )
}

class AguOutput(val addressWidth: Int, val numSpatialOutputs: Int) extends Bundle {
  val addrs = Vec(numSpatialOutputs, UInt(addressWidth.W))

  /** First / last beat of a run of consecutive beats on the same element (innermost loop only). */
  val isFirst = Bool()
  val isLast = Bool()

  /** First access to this element in the whole launch: every stride-0 (reduction) dim is at counter 0. */
  val isUniqueFirst = Bool()
}

/** Affine Address Generation Unit (AGU). This module generates a stream of addresses based on nested loop parameters.
  * It combines a temporal iteration (looping over time) with a spatial expansion (generating multiple parallel
  * addresses per cycle).
  * @param nTemporalDims
  *   Number of nested loops to iterate through.
  * @param spatialDimSizes
  *   Dimensions of the spatial hardware array (e.g., Seq(4, 4) for a 16-lane output).
  * @param queueDepth
  *   The depth of the internal Decoupled queues for each address output.
  */
class AffineAgu(affineConfig: AffineAguConfig) extends Module {

  /** Total number of parallel address outputs calculated as the product of all spatial dimensions. */
  val numSpatialOutputs = affineConfig.spatialDimSizes.fold(1)(_ * _)

  val io = IO(new Bundle {

    /** Pulse high to begin address generation. */
    val start = Input(Bool())

    /** Runtime configuration for strides, bounds, and base address. */
    val config = Input(chiselTypeOf(affineConfig))

    /** Vector of Decoupled interfaces providing calculated addresses. */
    val addrs = Decoupled(new AguOutput(affineConfig.addrWidth, numSpatialOutputs))

    /** High when the AGU is idle and has finished its current iteration bounds. */
    val done = Output(Bool())
  })

  // State definitions
  object State extends ChiselEnum { val idle, busy = Value; }
  val state = RegInit(State.idle)
  // Go to busy state on start signal
  when(state === State.idle && io.start) { state := State.busy; }

  // Counter registers for each temporal dimension
  val temporalCounters = RegInit(VecInit(Seq.fill(affineConfig.nTemporalDims)(0.U(affineConfig.addrWidth.W))))

  // Check whether the given temporal dimension wraps, ie. is at its last count.
  def temporalWraps(i: Int): Bool = temporalCounters(i) + 1.U >= io.config.temporalBounds(i)

  // The start address of the current iteration of each temporal dim.
  val dimStartAddress = Reg(Vec(affineConfig.nTemporalDims, UInt(affineConfig.addrWidth.W)))
  when(state === State.idle && io.start) { dimStartAddress.foreach(_ := io.config.baseAddr) }
  val temporalAddress = dimStartAddress(0)

  // Simulation-only check that the incremental address computations still match the naive way to compute them.
  private val countedAddress = io.config.baseAddr + temporalCounters
    .zip(io.config.temporalStrides)
    .map { case (counter, stride) => counter * stride }
    .reduce(_ + _)
  assert(state =/= State.busy || temporalAddress === countedAddress, "AffineAgu: running address diverged")

  // Calculate final addresses by applying spatial strides
  val addresses = VecInit(
    for (outputIdx <- 0 until numSpatialOutputs) yield {
      var addrOffset = 0.U(affineConfig.addrWidth.W)
      var multiplier = 1.U(affineConfig.addrWidth.W)

      for (dim <- affineConfig.spatialDimSizes.indices) {
        val dimSize = affineConfig.spatialDimSizes(dim)
        val dimIndex = (outputIdx.U / multiplier) % dimSize.U
        addrOffset = addrOffset + (dimIndex * io.config.spatialStrides(dim))
        multiplier = multiplier * dimSize.U
      }

      temporalAddress + addrOffset
    }
  )

  // Advance when all consumers are ready
  val advance = io.addrs.ready && state === State.busy

  // Address generation is done when all bounds have hit their limit
  val allDone = (0 until affineConfig.nTemporalDims).map(temporalWraps).reduce(_ && _)

  // First / last beat of a run on the same element. Only the innermost dim is considered:
  // reuse across outer loops is not cached, the element is re-read and re-written.
  val isFirst =
    // when innermost stride != 0, always get new element
    io.config.temporalStrides(0) =/= 0.U ||
      // otherwise only access it the first time
      temporalCounters(0) === 0.U

  val isLast = io.config.temporalStrides(0) =/= 0.U || temporalWraps(0)

  io.addrs.valid := state === State.busy
  io.addrs.bits.addrs := addresses
  io.addrs.bits.isFirst := isFirst
  io.addrs.bits.isLast := isLast
  // A stride-0 dim does not move the address, so the element is revisited for each of its iterations.
  io.addrs.bits.isUniqueFirst := io.config.temporalStrides
    .zip(temporalCounters)
    .map { case (stride, counter) => stride =/= 0.U || counter === 0.U }
    .reduce(_ && _)

  when(advance && allDone) { state := State.idle; }
  when(advance) { incrementCounters(); }

  // Function to increment counters in nested loop fashion
  def incrementCounters(): Unit = {
    val carries = Wire(Vec(affineConfig.nTemporalDims + 1, Bool()))
    carries(0) := true.B
    for (i <- 0 until affineConfig.nTemporalDims) {
      val wraps = temporalWraps(i)
      when(carries(i)) {
        when(wraps) {
          temporalCounters(i) := 0.U
        }.otherwise {
          temporalCounters(i) := temporalCounters(i) + 1.U
          val next = dimStartAddress(i) + io.config.temporalStrides(i)
          (0 to i).foreach(dimStartAddress(_) := next)
        }
      }
      // Carry propagates when this dimension wraps (or is unused)
      carries(i + 1) := carries(i) && wraps
    }
  }

  // Done signal
  io.done := state === State.idle;
}
