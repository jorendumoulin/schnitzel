package axi

import chisel3._

// AXI Demultiplexer: one master port -> numOuts slave ports, routed by address.
//
// AR/AW: requests are routed to the slave port whose address range matches the transaction
// address (addrMap).
//
// cfg   -- AXIConfig for both in and outs ports (same ID width)
// numOuts -- number of slave ports
// addrMap -- address ranges for each slave port (numOuts-1 entries, last port is catch-all)
class AXIDemux(cfg: AXIConfig, numOuts: Int, addrMap: Seq[(Long, Long)]) extends Module {

  require(
    addrMap.length == numOuts - 1,
    "addrMap must have numOuts-1 entries; the last port is the default catch-all"
  )

  val io = IO(new Bundle {
    val in = Flipped(new AXIBundle(cfg));
    val outs = Vec(numOuts, new AXIBundle(cfg));
  })

  val sel = Module(new AXISelDemux(cfg, numOuts))
  sel.io.in <> io.in
  io.outs <> sel.io.outs

  // Address decode: returns the index of the slave port whose range contains addr.
  // Ports 0 .. numOuts-2 are matched against addrMap; port numOuts-1 is the catch-all.
  def decode(addr: UInt): UInt =
    addrMap.zipWithIndex.foldRight((numOuts - 1).U(sel.idxBits.W)) { case ((entry, i), otherwise) =>
      val (base, size) = entry
      Mux(addr >= base.U && addr < (base + size).U, i.U(sel.idxBits.W), otherwise)
    }

  sel.io.arSel := decode(io.in.ar.bits.addr)
  sel.io.awSel := decode(io.in.aw.bits.addr)
}

object AXIDemux {

  /** Instantiate an [[AXIDemux]] and wire its input to `input`. The AXI config
    * is derived from `input`; `numOuts` is `addrMap.length + 1` (last port is
    * the catch-all).
    */
  def apply(input: AXIBundle, addrMap: Seq[(Long, Long)]): AXIDemux = {
    val demux = Module(new AXIDemux(input.cfg, addrMap.length + 1, addrMap))
    demux.io.in <> input
    demux
  }
}
