package fpga

import chisel3._

import axi.{AXIBundle, AXIConfig}

/** An AXI4 master port with Xilinx's signal names (`awvalid`, `awaddr`, ...), so that Vivado's
  * IP Integrator recognises it as an interface when the module is used in a block design. As a
  * slave port, use it `Flipped`. No user signals.
  *
  * `addrWidth` may differ from `cfg.addrWidth` (e.g. to show IP Integrator a smaller address
  * space): the address is cut or zero-extended.
  */
class XilinxAXI(cfg: AXIConfig, addrWidth: Int) extends Bundle {
  def this(cfg: AXIConfig) = this(cfg, cfg.addrWidth)

  val awvalid = Output(Bool())
  val awready = Input(Bool())
  val awid = Output(UInt(cfg.idWidth.W))
  val awaddr = Output(UInt(addrWidth.W))
  val awlen = Output(UInt(cfg.lenWidth.W))
  val awsize = Output(UInt(cfg.sizeWidth.W))
  val awburst = Output(UInt(cfg.burstWidth.W))
  val awlock = Output(Bool())
  val awcache = Output(UInt(cfg.cacheWidth.W))
  val awprot = Output(UInt(cfg.protWidth.W))
  val awqos = Output(UInt(cfg.qosWidth.W))
  val awregion = Output(UInt(cfg.regionWidth.W))
  val wvalid = Output(Bool())
  val wready = Input(Bool())
  val wdata = Output(UInt(cfg.dataWidth.W))
  val wstrb = Output(UInt(cfg.strbWidth.W))
  val wlast = Output(Bool())
  val bvalid = Input(Bool())
  val bready = Output(Bool())
  val bid = Input(UInt(cfg.idWidth.W))
  val bresp = Input(UInt(cfg.respWidth.W))
  val arvalid = Output(Bool())
  val arready = Input(Bool())
  val arid = Output(UInt(cfg.idWidth.W))
  val araddr = Output(UInt(addrWidth.W))
  val arlen = Output(UInt(cfg.lenWidth.W))
  val arsize = Output(UInt(cfg.sizeWidth.W))
  val arburst = Output(UInt(cfg.burstWidth.W))
  val arlock = Output(Bool())
  val arcache = Output(UInt(cfg.cacheWidth.W))
  val arprot = Output(UInt(cfg.protWidth.W))
  val arqos = Output(UInt(cfg.qosWidth.W))
  val arregion = Output(UInt(cfg.regionWidth.W))
  val rvalid = Input(Bool())
  val rready = Output(Bool())
  val rid = Input(UInt(cfg.idWidth.W))
  val rdata = Input(UInt(cfg.dataWidth.W))
  val rresp = Input(UInt(cfg.respWidth.W))
  val rlast = Input(Bool())
}

object XilinxAXI {

  /** Connect `port` to `axi`: as a master port to the master `axi` drives (`isMaster`), or as a
    * slave port to the slave `axi` leads to.
    */
  def attach(port: XilinxAXI, axi: AXIBundle, isMaster: Boolean): Unit = {
    // towards the slave, and back
    def fwd(p: Data, a: Data): Unit = if (isMaster) p := a else a := p
    def bwd(p: Data, a: Data): Unit = if (isMaster) a := p else p := a

    fwd(port.awvalid, axi.aw.valid); bwd(port.awready, axi.aw.ready)
    fwd(port.awid, axi.aw.bits.id); fwd(port.awaddr, axi.aw.bits.addr)
    fwd(port.awlen, axi.aw.bits.len); fwd(port.awsize, axi.aw.bits.size)
    fwd(port.awburst, axi.aw.bits.burst); fwd(port.awlock, axi.aw.bits.lock)
    fwd(port.awcache, axi.aw.bits.cache); fwd(port.awprot, axi.aw.bits.prot)
    fwd(port.awqos, axi.aw.bits.qos); fwd(port.awregion, axi.aw.bits.region)
    fwd(port.wvalid, axi.w.valid); bwd(port.wready, axi.w.ready)
    fwd(port.wdata, axi.w.bits.data); fwd(port.wstrb, axi.w.bits.strb); fwd(port.wlast, axi.w.bits.last)
    bwd(port.bvalid, axi.b.valid); fwd(port.bready, axi.b.ready)
    bwd(port.bid, axi.b.bits.id); bwd(port.bresp, axi.b.bits.resp)
    fwd(port.arvalid, axi.ar.valid); bwd(port.arready, axi.ar.ready)
    fwd(port.arid, axi.ar.bits.id); fwd(port.araddr, axi.ar.bits.addr)
    fwd(port.arlen, axi.ar.bits.len); fwd(port.arsize, axi.ar.bits.size)
    fwd(port.arburst, axi.ar.bits.burst); fwd(port.arlock, axi.ar.bits.lock)
    fwd(port.arcache, axi.ar.bits.cache); fwd(port.arprot, axi.ar.bits.prot)
    fwd(port.arqos, axi.ar.bits.qos); fwd(port.arregion, axi.ar.bits.region)
    bwd(port.rvalid, axi.r.valid); fwd(port.rready, axi.r.ready)
    bwd(port.rid, axi.r.bits.id); bwd(port.rdata, axi.r.bits.data)
    bwd(port.rresp, axi.r.bits.resp); bwd(port.rlast, axi.r.bits.last)
    // no user signals on the port
    if (isMaster) { axi.b.bits.user := 0.U; axi.r.bits.user := 0.U }
    else { axi.aw.bits.user := 0.U; axi.w.bits.user := 0.U; axi.ar.bits.user := 0.U }
  }
}
