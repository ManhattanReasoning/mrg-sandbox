"""The CPU-free platform, the default: LiteEth hardware UDP/IP + Etherbone.

Same board, same user-design wrapper (WishboneCDC, optional solve counter and
GPIO), same identity ROM placeholder, but no VexRiscv, ROM, SRAM, firmware or
lwIP. The network side is LiteEth's hardware stack:

    RMII PHY -> RX gate (shut until the identity is valid)
             -> LiteEthUDPIPCore (ARP, ICMP echo, IPv4, UDP; MAC/IP from the ROM)
             -> UDP port 1234 -> RX admit FIFO -> Etherbone (Wishbone master)
             -> PlatformBus:
                  0x9000_0000  user region, 2 KB (WishboneCDC -> user_design)
                  0xA000_0000  identity ROM, 2 KB, read-only
                  0xC000_0000  status block, 64 B (status.py), SEQ writable

The bus is built by hand: there is no CSR bank, no CPU and no memory other
than these three regions, so nothing else is reachable from the network.
The MDIO pins belong to a state machine (mdio.py) that brings the LAN8720A
up at 100/full exactly like sw/phy.h and then polls the link.

Compared with stock LiteEth Etherbone (``LiteEthEtherbone``), this platform:

* puts ``EtherboneRxFifo`` between the UDP port and the Etherbone decoder.
  Its input never stalls. A request is admitted whole, only if there is room
  for a maximum-size one when it starts, and committed only if it is well
  formed: Etherbone magic, one record whose word count matches its header,
  no receive (CRC) error. Anything else is dropped whole and counted. Stock
  Etherbone lets backpressure reach the MAC, which cannot stall the PHY, so
  beats were lost mid-packet; on hardware that locked the core up until the
  FPGA was reloaded (eth-hw prototype, two of two stress runs).
* keeps the ARP cache entry (stock LiteEth clears it every second, which
  costs an ARP exchange on the next reply);
* answers only unicast to its own IP (``with_ip_broadcast=False``);
* counts executed records (status RECORDS) so a host can tell, after a lost
  reply, how many of its requests ran.

Run on hardware: build with MRG_PLATFORM unset or etherbone (soc.py dispatches here).
"""

from liteeth.common import (
    eth_etherbone_mmap_description,
    eth_etherbone_packet_user_description,
    eth_etherbone_record_description,
    eth_udp_user_description,
    etherbone_record_header,
)
from liteeth.core import LiteEthUDPIPCore
from liteeth.frontend.etherbone import (
    LiteEthEtherbonePacketRX,
    LiteEthEtherbonePacketTX,
    LiteEthEtherboneProbe,
    LiteEthEtherboneRecordDepacketizer,
    LiteEthEtherboneRecordPacketizer,
    LiteEthEtherboneRecordSender,
    LiteEthEtherboneWishboneMaster,
)
from litex.gen import LiteXModule
from litex.soc.interconnect import stream, wishbone
from litex.soc.interconnect.packet import Arbiter, Dispatcher, PacketFIFO
from migen import (
    FSM,
    Cat,
    ClockDomain,
    ClockDomainsRenamer,
    ClockSignal,
    If,
    Memory,
    Mux,
    NextState,
    NextValue,
    ResetSignal,
    Signal,
)
from migen.fhdl.specials import Tristate
from migen.genlib.cdc import MultiReg

from .identity import load_placeholder
from .identity_rom import IdentityROM
from .mdio import PhyBringUp
from .memmap import (
    CONTROL_CLK_FREQ,
    IDENTITY_BASE,
    IDENTITY_SIZE,
    STATUS_BASE,
    STATUS_SIZE,
    USER_BASE,
    USER_SIZE,
)
from .platform_bus import PlatformBus, Region
from .status import StatusBlock

UDP_PORT = 1234
ETHERBONE_MAGIC = 0x4E6F
#: Etherbone's record FIFO (RecordReceiver ``buffer_depth``), in words. It
#: holds a whole record's payload (write base, writes, base-return address,
#: read addresses) before any of it runs.
RECORD_BUFFER_DEPTH = 256
#: Largest request the RX FIFO admits, in 32-bit words: the 3 header words
#: (Etherbone header, record header) plus a payload that fits the record
#: FIFO. A larger record never fits there: the FIFO waits for a ``last`` that
#: cannot enter, and Etherbone stops answering until the FPGA is reloaded
#: (seen on hardware with 1 write + 255 reads, a 258-word payload; one
#: such datagram from anyone on the LAN was enough). Such a request is
#: dropped whole and counted in RX_MALFORMED instead.
MAX_REQUEST_WORDS = 3 + RECORD_BUFFER_DEPTH
#: Default RX FIFO depth in words (4 DP16KD at 2048 x 9 each).
RX_FIFO_DEPTH = 2048
#: Bus timeout (sys cycles, 1.3 ms at 50 MHz) for a user design that never acks.
BUS_TIMEOUT_CYCLES = 2**16


class EtherboneRxFifo(LiteXModule):
    """Whole-packet admit/validate/drop FIFO for Etherbone requests.

    ``sink`` (from the UDP port, 32-bit) is always ready. At a packet's first
    word the packet is admitted only if at least ``max_words`` words are
    free and a parameter slot is free; otherwise it is dropped whole
    (``drops``). An admitted packet is written as it arrives and committed at
    its last word only if it is a well-formed single-record Etherbone
    request; otherwise the write pointer rolls back (``malformed``).
    ``source`` only ever carries committed packets, so the Etherbone decoder
    sees complete, consistent requests in arrival order.

    Well formed: word 0 has the Etherbone magic; then either the probe flag
    (PF) is set and the packet has at least one word after the 8-byte header
    (LiteEth answers a probe only when a payload word follows), or word 2 is
    a record header whose
    counts give exactly the packet's length:
    3 + (wcount ? 1 + wcount : 0) + (rcount ? 1 + rcount : 0) words, with
    wcount + rcount > 0; and no word carries the receive error flag (LiteEth
    sets it on the last word of a frame with a bad CRC).

    Words arrive with the first byte on the wire in bits 7:0 (LiteEth's
    8 -> 32 bit converter), so the 16-bit magic 0x4E6F reads as 0x6F4E.
    """

    def __init__(
        self, depth=RX_FIFO_DEPTH, max_words=MAX_REQUEST_WORDS, param_depth=32
    ):
        if depth & (depth - 1):
            raise ValueError("depth must be a power of two")
        if depth < 2 * max_words:
            raise ValueError("depth must hold at least two maximum-size requests")
        layout = eth_udp_user_description(32)
        self.sink = sink = stream.Endpoint(layout)
        self.source = source = stream.Endpoint(layout)
        self.drops = Signal(32)
        self.malformed = Signal(32)
        self.admitted = Signal(32)

        aw = (depth - 1).bit_length()
        mem = Memory(33, depth)  # data + last
        wport = mem.get_port(write_capable=True)
        rport = mem.get_port()  # synchronous read
        self.specials += mem, wport, rport

        # Parameters, one entry per committed packet: ip_address, length.
        self.params = params = stream.SyncFIFO(
            [("ip_address", 32), ("length", 16)], param_depth
        )

        wr_ptr = Signal(aw + 1)
        wr_commit = Signal(aw + 1)
        commit_seen = Signal(aw + 1)  # wr_commit, two cycles late (see read side)
        commit_d = Signal(aw + 1)
        rd_ptr = Signal(aw + 1)
        self.sync += [commit_d.eq(wr_commit), commit_seen.eq(commit_d)]

        # ---- write side ----
        in_pkt = Signal()  # inside a packet (admitted or dropped)
        keep = Signal()  # the current packet is being written
        bad = Signal()  # ... but will be rolled back
        count = Signal(10)  # words written so far in this packet
        is_probe = Signal()
        expected = Signal(10)
        ip = Signal(32)

        first = Signal()
        used = Signal(aw + 1)
        admit = Signal()
        self.comb += [
            sink.ready.eq(1),
            first.eq(~in_pkt),
            used.eq(wr_ptr - rd_ptr),
            admit.eq((used <= depth - max_words) & (params.level < param_depth - 1)),
        ]

        writing = Signal()
        self.comb += [
            writing.eq(
                sink.valid
                & Mux(first, admit & ~sink.last, keep & ~bad & (count < max_words))
            ),
            wport.adr.eq(wr_ptr[:aw]),
            wport.dat_w.eq(Cat(sink.data, sink.last)),
            wport.we.eq(writing),
        ]

        # Header checks on the fly: word 0 (magic, flags), word 2 (record header).
        w = sink.data
        magic_ok = Signal()
        self.comb += magic_ok.eq(Cat(w[8:16], w[0:8]) == ETHERBONE_MAGIC)
        wcount = w[16:24]
        rcount = w[24:32]
        exp_now = Signal(10)
        self.comb += exp_now.eq(
            3 + Mux(wcount != 0, wcount + 1, 0) + Mux(rcount != 0, rcount + 1, 0)
        )

        # Is the packet good, judged at its last word?
        good_last = Signal()
        n_words = Signal(10)
        self.comb += [
            n_words.eq(count + 1),
            good_last.eq(
                ~bad
                & ~(sink.error != 0)
                & (count < max_words)
                & ((is_probe & (n_words >= 3)) | (~is_probe & (n_words == expected)))
            ),
        ]

        self.comb += [
            params.sink.ip_address.eq(ip),
            params.sink.length.eq(Cat(0, 0, n_words)),  # words * 4
            params.sink.valid.eq(sink.valid & sink.last & ~first & keep & good_last),
        ]

        self.sync += If(
            sink.valid,
            If(
                first,
                in_pkt.eq(~sink.last),
                keep.eq(admit),
                bad.eq(0),
                count.eq(1),
                expected.eq(0),
                ip.eq(sink.ip_address),
                is_probe.eq(w[16]),
                If(~admit, self.drops.eq(self.drops + 1)),
                If(admit & ~sink.last, wr_ptr.eq(wr_ptr + 1)),
                If(~magic_ok | (sink.error != 0), bad.eq(1)),
                # A one-word packet is never well formed.
                If(admit & sink.last, self.malformed.eq(self.malformed + 1)),
            ).Else(
                If(writing, wr_ptr.eq(wr_ptr + 1), count.eq(count + 1)),
                If(keep & ((count >= max_words) | (sink.error != 0)), bad.eq(1)),
                If(
                    keep & (count == 2) & ~is_probe,
                    expected.eq(exp_now),
                    If((wcount == 0) & (rcount == 0), bad.eq(1)),
                ),
                If(
                    sink.last,
                    in_pkt.eq(0),
                    If(
                        keep,
                        If(
                            good_last,
                            wr_commit.eq(wr_ptr + 1),
                            self.admitted.eq(self.admitted + 1),
                        ).Else(
                            wr_ptr.eq(wr_commit),
                            self.malformed.eq(self.malformed + 1),
                        ),
                    ),
                ),
            ),
        )

        # ---- read side ----
        # rport.adr is the word the output will show next cycle, so rport.dat_r
        # is always mem[rd_ptr]. A word becomes readable two cycles after its
        # commit (commit_seen), by when the synchronous read has seen it.
        avail = Signal()
        pop = Signal()
        self.comb += [
            avail.eq((rd_ptr != commit_seen) & params.source.valid),
            source.valid.eq(avail),
            source.data.eq(rport.dat_r[:32]),
            source.last.eq(rport.dat_r[32]),
            source.last_be.eq(Cat(0, 0, 0, rport.dat_r[32])),
            source.ip_address.eq(params.source.ip_address),
            source.length.eq(params.source.length),
            source.src_port.eq(UDP_PORT),
            source.dst_port.eq(UDP_PORT),
            pop.eq(source.valid & source.ready),
            params.source.ready.eq(pop & source.last),
            rport.adr.eq(Mux(pop, rd_ptr + 1, rd_ptr)[:aw]),
        ]
        self.sync += If(pop, rd_ptr.eq(rd_ptr + 1))


def _reverse_bytes(s):
    return Cat(s[24:32], s[16:24], s[8:16], s[0:8])


class RecordReceiver(LiteXModule):
    """LiteEthEtherboneRecordReceiver with one fix.

    Stock LiteEth (276c9e37) does not pop the base-return-address word when
    a record has writes *and* reads: RECEIVE_BASE_RET_ADDR latches it but
    leaves it in the FIFO, so it is also executed as the first read address,
    the reply's words are shifted by one, and the record's last read address
    is left over and decoded as the start of a new record, corrupting the
    next request. Found in this platform's end-to-end simulation
    (tests/sim/test_eb_e2e.py::test_write_then_read_in_one_record). Fixed by
    popping the word there, as IDLE does for a read-only record.
    """

    def __init__(self, buffer_depth=4):
        self.sink = sink = stream.Endpoint(eth_etherbone_record_description(32))
        self.source = source = stream.Endpoint(eth_etherbone_mmap_description(32))

        assert buffer_depth <= 256
        self.fifo = fifo = PacketFIFO(
            eth_etherbone_record_description(32),
            payload_depth=buffer_depth,
            param_depth=1,
            buffered=True,
        )
        self.comb += sink.connect(fifo.sink)

        base_addr = Signal(32, reset_less=True)
        base_addr_update = Signal()
        self.sync += If(base_addr_update, base_addr.eq(fifo.source.data))

        count = Signal(max=512, reset_less=True)

        self.fsm = fsm = FSM(reset_state="IDLE")
        fsm.act(
            "IDLE",
            fifo.source.ready.eq(1),
            NextValue(count, 0),
            If(
                fifo.source.valid,
                base_addr_update.eq(1),
                If(
                    fifo.source.wcount,
                    NextState("RECEIVE_WRITES"),
                ).Elif(
                    fifo.source.rcount,
                    NextState("RECEIVE_READS"),
                ),
            ),
        )
        fsm.act(
            "RECEIVE_WRITES",
            source.valid.eq(fifo.source.valid),
            source.last.eq(count == fifo.source.wcount - 1),
            source.last_be.eq(source.last << 3),
            source.count.eq(fifo.source.wcount),
            source.be.eq(fifo.source.byte_enable),
            source.addr.eq(base_addr[2:] + count),
            source.we.eq(1),
            source.data.eq(fifo.source.data),
            fifo.source.ready.eq(source.ready),
            If(
                source.valid & source.ready,
                NextValue(count, count + 1),
                If(
                    source.last,
                    If(
                        fifo.source.rcount,
                        NextState("RECEIVE_BASE_RET_ADDR"),
                    ).Else(
                        NextState("IDLE"),
                    ),
                ),
            ),
        )
        fsm.act(
            "RECEIVE_BASE_RET_ADDR",
            NextValue(count, 0),
            fifo.source.ready.eq(1),  # the fix: consume the base return address
            If(
                fifo.source.valid,
                base_addr_update.eq(1),
                NextState("RECEIVE_READS"),
            ),
        )
        fsm.act(
            "RECEIVE_READS",
            source.valid.eq(fifo.source.valid),
            source.last.eq(count == fifo.source.rcount - 1),
            source.last_be.eq(source.last << 3),
            source.count.eq(fifo.source.rcount),
            source.be.eq(fifo.source.byte_enable),
            source.base_addr.eq(base_addr),
            source.addr.eq(fifo.source.data[2:]),
            fifo.source.ready.eq(source.ready),
            If(
                source.valid & source.ready,
                NextValue(count, count + 1),
                If(
                    source.last,
                    NextState("IDLE"),
                ),
            ),
        )


class Record(LiteXModule):
    """LiteEthEtherboneRecord (big-endian) built on the fixed RecordReceiver."""

    def __init__(self, buffer_depth=4):
        self.sink = sink = stream.Endpoint(eth_etherbone_packet_user_description(32))
        self.source = source = stream.Endpoint(
            eth_etherbone_packet_user_description(32)
        )

        self.depacketizer = depacketizer = LiteEthEtherboneRecordDepacketizer()
        self.receiver = receiver = RecordReceiver(buffer_depth)
        self.comb += [
            sink.connect(depacketizer.sink),
            depacketizer.source.connect(receiver.sink),
            receiver.sink.data.eq(_reverse_bytes(depacketizer.source.data)),
        ]

        # The reply goes to the IP the request came from.
        first = Signal(reset=1)
        last_ip_address = Signal(32, reset_less=True)
        self.sync += If(
            sink.valid & sink.ready,
            If(first, last_ip_address.eq(sink.ip_address)),
            first.eq(sink.last),
        )

        self.sender = sender = LiteEthEtherboneRecordSender(buffer_depth)
        self.packetizer = packetizer = LiteEthEtherboneRecordPacketizer()
        self.comb += [
            sender.source.connect(packetizer.sink),
            packetizer.source.connect(source),
            source.length.eq(
                etherbone_record_header.length
                + (sender.source.wcount != 0) * 4
                + sender.source.wcount * 4
                + (sender.source.rcount != 0) * 4
                + sender.source.rcount * 4
            ),
            source.ip_address.eq(last_ip_address),
            packetizer.sink.data.eq(_reverse_bytes(sender.source.data)),
        ]


class PlatformEtherbone(LiteXModule):
    """LiteEthEtherbone (master mode) with the RX admit FIFO in front.

    Same blocks as ``liteeth.frontend.etherbone.LiteEthEtherbone``; only the
    packet layer differs (stock connects the UDP port straight to the
    decoder). Runs in this module's ``sys``; ``cd`` is the domain the UDP
    port's CDC delivers into (the SoC's sys clock under another name, because
    the UDP/IP core's own ``sys`` is renamed to the PHY clock).
    """

    def __init__(
        self,
        udp,
        udp_port=UDP_PORT,
        buffer_depth=RECORD_BUFFER_DEPTH,
        cd="sys",
        rx_fifo_depth=RX_FIFO_DEPTH,
        rx_fifo_max_words=None,
    ):
        port = udp.crossbar.get_port(udp_port, dw=32, cd=cd)
        if rx_fifo_max_words is None:
            rx_fifo_max_words = 3 + buffer_depth  # the record must fit (see above)
        self.tx = tx = LiteEthEtherbonePacketTX(udp_port)
        self.rx = rx = LiteEthEtherbonePacketRX()
        self.rxfifo = rxfifo = EtherboneRxFifo(
            rx_fifo_depth, max_words=rx_fifo_max_words
        )
        self.comb += [
            port.source.connect(rxfifo.sink),
            rxfifo.source.connect(rx.sink),
            tx.source.connect(port.sink),
        ]

        self.probe = probe = LiteEthEtherboneProbe()
        self.record = record = Record(buffer_depth=buffer_depth)
        dispatcher = Dispatcher(rx.source, [probe.sink, record.sink])
        self.comb += dispatcher.sel.eq(~rx.source.pf)
        arbiter = Arbiter([probe.source, record.source], tx.sink)
        self.submodules += dispatcher, arbiter

        self.master = master = LiteEthEtherboneWishboneMaster()
        self.comb += [
            record.receiver.source.connect(master.sink),
            master.source.connect(record.sender.sink),
        ]
        self.bus = master.bus

        # Records executed: the last access of each record has been done
        # (and, for reads, its reply word queued).
        self.records = Signal(32)
        rs = record.receiver.source
        rfsm = record.receiver.fsm
        done = Signal()
        self.comb += done.eq(
            rs.valid
            & rs.ready
            & rs.last
            & (
                rfsm.ongoing("RECEIVE_READS")
                | (
                    rfsm.ongoing("RECEIVE_WRITES")
                    & (record.receiver.fifo.source.rcount == 0)
                )
            )
        )
        self.sync += If(done, self.records.eq(self.records + 1))
        self.activity = done


class EtherboneCore(LiteXModule):
    """Everything between the PHY's streams and the user-region bus.

    Args:
        phy: object with ``dw`` (8), ``sink`` and ``source`` endpoints in the
            eth_tx / eth_rx domains (LiteEthPHYRMII, or a test stand-in).
        user_bus: Wishbone interface of the user region (cd_sys side).
        user_busy: WishboneCDC.busy (or None).
        identity_init: the identity ROM contents (default: the placeholder).
        clk_freq: sys clock (Hz).
        mdio: PhyBringUp keyword arguments, or None for no MDIO block.
        buffer_depth: Etherbone record buffers (<= 256; 256 lets one full
            255-read record in without stalling).
        rx_fifo_depth: EtherboneRxFifo words.
        rx_fifo_max_words: largest request admitted (default: 3 + buffer_depth,
            so every admitted record fits the record FIFO; simulations only).
        arp_keep: keep the ARP cache entry instead of clearing it every second.
        bus_timeout: PlatformBus timeout (sys cycles).
        etherbone_cd: create the ``etherbone`` clock domain (= sys).
        etherbone_cls: the Etherbone block (default PlatformEtherbone); the
            simulations swap in stock variants for comparison.

    Domains: sys (bus, Etherbone, identity, status, MDIO), eth_rx/eth_tx
    (the UDP/IP core), plus ``etherbone`` = sys, created here.
    """

    def __init__(
        self,
        phy,
        user_bus,
        user_busy=None,
        identity_init=None,
        clk_freq=CONTROL_CLK_FREQ,
        mdio=None,
        buffer_depth=256,
        rx_fifo_depth=RX_FIFO_DEPTH,
        rx_fifo_max_words=None,
        arp_keep=True,
        bus_timeout=BUS_TIMEOUT_CYCLES,
        etherbone_cd=True,
        etherbone_cls=None,
    ):
        if identity_init is None:
            identity_init = load_placeholder()

        # Identity first: its `ok` opens the network.
        id_bus = wishbone.Interface(data_width=32, adr_width=9)
        self.identity = identity = IdentityROM(identity_init, id_bus)

        # RX gate: every frame is dropped before the MAC until the identity
        # is valid. (Gating the pads instead would stop nextpnr packing the
        # input registers into the I/O cells.)
        ok_rx = Signal()
        self.specials += MultiReg(identity.ok, ok_rx, "eth_rx")
        raw = phy.source
        gated = stream.Endpoint(raw.description)
        self.comb += [
            raw.connect(gated, omit={"valid", "ready"}),
            gated.valid.eq(raw.valid & ok_rx),
            raw.ready.eq(gated.ready | ~ok_rx),
        ]
        phy.source = gated

        # UDP/IP core at 8 bits in the PHY clock domain, MAC and IP as
        # run-time signals from the identity ROM. They are static from before
        # the gate opens, so crossing into eth_rx/eth_tx needs no sync.
        ethcore = LiteEthUDPIPCore(
            phy=phy,
            mac_address=identity.mac_address,
            ip_address=identity.ip_address,
            clk_freq=clk_freq,
            dw=8,
            with_ip_broadcast=False,
            with_sys_datapath=False,
        )
        self.ethcore = ClockDomainsRenamer({"sys": "eth_rx"})(ethcore)
        if arp_keep:
            # Note: the ARP cache's clock is the PHY's (eth_rx), so its 1 s
            # clear period is the PHY clock's; irrelevant once disabled.
            self.comb += ethcore.arp.table.cache.clear_enable.eq(0)

        # The UDP port's CDC delivers into "etherbone": sys under another
        # name, because the core's own "sys" is renamed to the PHY clock.
        # (Simulations clock it themselves: etherbone_cd=False.)
        if etherbone_cd:
            self.cd_etherbone = ClockDomain()
            self.comb += [
                self.cd_etherbone.clk.eq(ClockSignal("sys")),
                self.cd_etherbone.rst.eq(ResetSignal("sys")),
            ]
        self.etherbone = eb = (etherbone_cls or PlatformEtherbone)(
            ethcore.udp,
            UDP_PORT,
            buffer_depth=buffer_depth,
            cd="etherbone",
            rx_fifo_depth=rx_fifo_depth,
            **(
                {}
                if rx_fifo_max_words is None
                else {"rx_fifo_max_words": rx_fifo_max_words}
            ),
        )

        # MDIO.
        if mdio is not None:
            self.mdio = PhyBringUp(clk_freq, **mdio)
            link_state, phy_boot, phy_live = (
                self.mdio.link_state,
                self.mdio.regs_boot,
                self.mdio.regs_live,
            )
        else:
            self.mdio = None
            link_state = phy_boot = phy_live = 0

        # Bus and status.
        st_bus = wishbone.Interface(data_width=32, adr_width=4)
        self.bus = PlatformBus(
            eb.bus,
            [
                Region("user", USER_BASE, USER_SIZE, user_bus, busy=user_busy),
                Region("identity", IDENTITY_BASE, IDENTITY_SIZE, id_bus),
                Region("status", STATUS_BASE, STATUS_SIZE, st_bus),
            ],
            timeout_cycles=bus_timeout,
        )
        self.status = StatusBlock(
            st_bus,
            clk_freq,
            link_state=link_state,
            identity_ok=identity.ok,
            identity_bad=identity.bad,
            identity_done=identity.done,
            user_timeouts=self.bus.timeouts,
            user_stalled=self.bus.stalled,
            rx_drops=eb.rxfifo.drops,
            rx_malformed=eb.rxfifo.malformed,
            rx_packets=eb.rxfifo.admitted,
            bus_errors=self.bus.errors,
            phy_boot=phy_boot,
            phy_live=phy_live,
            records=eb.records,
        )

        # LED sources (active high here): identity ok, link, identity bad,
        # Etherbone activity (stretched to ~50 ms).
        self.led_identity_ok = identity.ok
        self.led_identity_bad = identity.bad
        self.led_link = Signal()
        if self.mdio is not None:
            self.comb += self.led_link.eq(self.mdio.link_up)
        self.led_activity = Signal()
        stretch = Signal(max=int(clk_freq * 0.05) + 1)
        self.sync += If(eb.activity, stretch.eq(int(clk_freq * 0.05))).Elif(
            stretch != 0, stretch.eq(stretch - 1)
        )
        self.comb += self.led_activity.eq(stretch != 0)


#: Ethernet's inter-frame gap, 12 byte times, in RMII clock (50 MHz) cycles:
#: a byte takes 4 cycles at 100 Mbit/s and 40 at 10 Mbit/s.
RMII_TX_GAP_CYCLES_100 = 12 * 4
RMII_TX_GAP_CYCLES_10 = 12 * 40


def set_rmii_tx_gap(phy):
    """Give LiteEthPHYRMII a real inter-frame gap; returns the cycle count.

    LiteEthMACGap waits ``phy.tx_gap_cycles`` PHY-clock cycles after a frame,
    or 12 when the PHY sets none (right for an 8-bit-per-cycle PHY). The RMII
    PHY sets none, but takes 4 clock cycles per byte at 100 Mbit/s, so frames
    queued back to back left with a 3-byte gap (about 17 bit times on the
    wire, against 96). On hardware (phase-3 soak) the link partner dropped
    exactly those frames: a reply that was ready before the previous one had
    finished, i.e. a shorter or faster record behind longer ones with 3+
    requests in flight (the eth-hw prototype's "missing reply when the record
    size changes"), lost its reply 7-10 times in 10; with this gap, 0 in 80
    bursts and 0 in 8311 packets of 70000-word FIFO reads. The simulations
    could not see it: the host model takes any frame.
    """
    cycles = Signal(max=RMII_TX_GAP_CYCLES_10 + 1)
    phy.comb += cycles.eq(
        Mux(phy.tx.speed, RMII_TX_GAP_CYCLES_100, RMII_TX_GAP_CYCLES_10)
    )
    phy.tx_gap_cycles = cycles
    return cycles


class _RMIIPads:
    """The PHY's data pads without MDC/MDIO, so LiteEth adds no MDIO CSRs."""

    def __init__(self, eth):
        self.tx_data, self.tx_en = eth.tx_data, eth.tx_en
        self.rx_data, self.crs_dv = eth.rx_data, eth.crs_dv


class CloudFPGAEtherboneSoC(LiteXModule):
    """The board top level for MRG_PLATFORM=etherbone (the default)."""

    def __init__(
        self,
        platform,
        solve_cycle_counter=None,
        gpio=None,
        spiflash=None,
        **core_kwargs,
    ):
        from liteeth.phy.rmii import LiteEthPHYRMII

        from .crg import CRG
        from .gpio import NO_GPIO
        from .soc import CloudFPGASoC, UserDesignWrapper
        from .spiflash import NO_SPIFLASH

        if gpio is None:
            gpio = NO_GPIO
        if spiflash is None:
            spiflash = NO_SPIFLASH
        self.crg = CRG(platform)
        eth = platform.request("eth")
        self.ethphy = LiteEthPHYRMII(
            clock_pads=self.crg.eth_clocks, pads=_RMIIPads(eth), refclk_cd=None
        )
        set_rmii_tx_gap(self.ethphy)

        self.user = UserDesignWrapper(solve_cycle_counter, gpio, spiflash)
        self.core = core = EtherboneCore(
            self.ethphy,
            self.user.bus,
            user_busy=self.user.cdc.busy,
            clk_freq=CONTROL_CLK_FREQ,
            mdio={},
            **core_kwargs,
        )
        # The same GPIO and SPI flash wiring as the CPU platform (they only
        # need self.user; the flash guard and read engine run in cd_sys,
        # 50 MHz on both platforms).
        CloudFPGASoC._add_user_gpio(self, platform, gpio)
        CloudFPGASoC._add_user_spiflash(self, platform, spiflash)

        # MDIO pins.
        self.comb += eth.mdc.eq(core.mdio.mdc)
        self.specials += Tristate(eth.mdio, core.mdio.o, core.mdio.oe, core.mdio.i)

        # LEDs, active low: D5 heartbeat, D6 identity ok, D7 link up,
        # D8 identity invalid, D9 Etherbone activity.
        led0 = platform.request("user_led", 0)
        ctr = Signal(26)
        self.sync += ctr.eq(ctr + 1)
        self.comb += led0.eq(ctr[25])
        for i, s in enumerate(
            [
                core.led_identity_ok,
                core.led_link,
                core.led_identity_bad,
                core.led_activity,
            ]
        ):
            self.comb += platform.request("user_led", i + 1).eq(~s)


def build_eb_soc(
    user_design_v,
    build_dir,
    compile_gateware=True,
    seed=None,
    build_name="cloud_fpga_soc",
    **core_kwargs,
):
    """Build the Etherbone platform around a user design (soc.build_soc's
    counterpart). The bitstream is ``<build_dir>/gateware/<build_name>.bit``
    and carries the identity placeholder, like the CPU platform's."""
    from .gpio import read_gpio_spec
    from .memmap import TIMING_TARGET_MHZ
    from .platform import ECP5EvalPlatform
    from .primitives import check_user_design
    from .spiflash import read_spiflash_spec

    # The authoritative primitive check, as in soc.build_soc: this stage
    # runs no user code (primitives.py).
    check_user_design(user_design_v)
    platform = ECP5EvalPlatform()
    platform.add_source(user_design_v)
    soc = CloudFPGAEtherboneSoC(
        platform,
        gpio=read_gpio_spec(user_design_v),
        spiflash=read_spiflash_spec(user_design_v),
        **core_kwargs,
    )
    freq_mhz = CONTROL_CLK_FREQ / 1e6
    platform.add_platform_command(
        f'FREQUENCY NET "{{sys_clk}}" {freq_mhz} MHZ;', sys_clk=soc.crg.cd_sys.clk
    )
    platform.add_platform_command(
        f'FREQUENCY NET "{{eth_clk}}" {freq_mhz} MHZ;', eth_clk=soc.crg.cd_eth.clk
    )
    platform.add_platform_command(
        f'FREQUENCY NET "{{user_clk}}" {TIMING_TARGET_MHZ} MHZ;',
        user_clk=soc.crg.cd_user.clk,
    )
    kw = {}
    if seed is not None:
        kw["seed"] = seed
    import os

    gw = os.path.join(build_dir, "gateware")
    platform.build(soc, build_dir=gw, build_name=build_name, run=compile_gateware, **kw)
    return build_dir
