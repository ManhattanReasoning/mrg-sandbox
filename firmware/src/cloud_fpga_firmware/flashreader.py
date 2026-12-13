"""SpiFlashReader: the platform's read engine for the SPI flash.

A user design that declares the ``spiflash_rd_*`` ports (spiflash.py has the
contract) gets this engine instead of the raw, guarded pins: it asks for
``length`` bytes at ``addr`` and receives a byte stream. The platform owns
every flash command:

* At start-up the engine sends RSTEN (0x66, never followed by RST: it only
  makes a flash left in continuous-read mode by an earlier design leave it)
  and then RDSR (0x05) to read the status register. If the flash's
  non-volatile QE bit (bit 6) is set, and the flash is not busy, every read
  uses **QREAD 0x6B** (1-1-4: command and address on DQ0, 8 dummy clocks,
  data on DQ0..DQ3); otherwise it uses **READ 0x03** (1-1-1, the single-line
  mode designs used before). ``mode`` says which (MODE_*), and ``status``
  holds the status register it read. The platform's host agent sets QE; a
  user design never writes any flash register.
* Only RSTEN, RDSR, READ and QREAD are ever generated (READER_COMMANDS), all
  from constants: no input of the engine reaches the command byte. The pads
  are still behind SpiFlashGuard (flashguard.py), which refuses everything
  outside its read-only allowlist anyway. tests/formal/ proves both over all
  input sequences.
* DQ2 (WP#/IO2) and DQ3 (HOLD#/IO3) are driven high at all times, except in
  a QREAD transaction from the falling SCK edge after the last address bit
  until CS# rises, when they are released for the flash to drive (the pads
  have pull-ups). Their output value is the constant 1, so the engine can
  never pull either low, and with QE = 0 it never releases them: the
  wrapper is safe whatever QE is.

Why 0x6B and not 0xEB (1-4-4): with 0x6B the command *and the address* go
out on DQ0 only, so the guard's single-line command parser stays exact and
IO2/IO3 never carry anything from the FPGA; 0xEB has no mode ("performance
enhance") byte, so no transaction can leave the flash in continuous-read
mode, where it would take the next command byte (ours, or the host's
openFPGALoader's) as an address; and 0x6B always has 8 dummy clocks, while
0xEB's depend on the volatile/non-volatile DC bits of the configuration
register. The cost is 20 more SCK cycles per transaction (40 vs 20 before
the first data nibble), nothing for the long sequential reads this is for.

Timing. The engine runs in cd_sys (fixed 50 MHz in every build and every
clock variant, unlike cd_user), with SCK = sys / 2 (about 25 MHz: inside
READ's 50 MHz and QREAD's 104 MHz limits for MX25L12833F at 3 V). The guard
registers the outputs once and the inputs once; with the flash's 8 ns
clock-to-output, the bit or nibble the flash shifts out after the falling
edge the engine drives at sys edge E is sampled at E + ``capture_delay`` (3),
a full sys period after the pad's falling edge and a period before the next
one. A transaction stalls with SCK high (the flash holds its output) when
the consumer has no room, so the stream is never dropped.

User side (cd_user, the ports in spiflash.py): ``SpiFlashReader`` wraps the
core with a toggle handshake for the request and an asynchronous FIFO for
the data.
"""

from migen import Cat, ClockDomainsRenamer, Constant, If, Module, Mux, Signal
from migen.genlib.cdc import MultiReg
from migen.genlib.fifo import AsyncFIFO, SyncFIFO
from migen.genlib.fsm import FSM, NextState, NextValue

MODE_PROBING = 0
MODE_SINGLE = 1
MODE_QUAD = 2
MODE_NAMES = {MODE_PROBING: "probing", MODE_SINGLE: "single", MODE_QUAD: "quad"}

CMD_RSTEN = 0x66
CMD_RDSR = 0x05
CMD_READ = 0x03
CMD_QREAD = 0x6B
# Every command byte the reader can send. All are in spiflash.ALLOWED_COMMANDS
# (the guard's allowlist), and none writes anything.
READER_COMMANDS = frozenset({CMD_RSTEN, CMD_RDSR, CMD_READ, CMD_QREAD})

QREAD_DUMMY = 8  # MX25L12833F: QREAD (6B) always has 8 dummy clocks
SR_WIP = 1 << 0
SR_QE = 1 << 6

# Transaction kinds.
_K_RSTEN, _K_RDSR, _K_READ = 0, 1, 2


class SpiFlashReaderCore(Module):
    """The read engine, one clock domain (``sync``; cd_sys in the SoC).

    Request: ``start`` (taken only while ``idle``) with ``addr`` and
    ``length`` (bytes; 0 = nothing). Stream: ``data`` with a one-cycle
    ``data_valid`` per byte, in address order; a new byte is only started
    while ``room`` is 1, and up to two started bytes can still arrive after
    ``room`` falls. ``mode``/``status``: see the module docstring.

    Flash side (to SpiFlashGuard's design side): ``cs_n``, ``sck``, ``dq_o``,
    ``dq_oe`` out, ``dq_i`` in.
    """

    def __init__(self, capture_delay=3, startup_cycles=64, wip_polls=255, cs_gap=3):
        assert capture_delay >= 1
        # Request side.
        self.start = Signal()
        self.addr = Signal(24)
        self.length = Signal(24)
        self.idle = Signal()
        # Stream side.
        self.data = Signal(8)
        self.data_valid = Signal()
        self.room = Signal(reset=1)
        # Status.
        self.mode = Signal(2)
        self.status = Signal(8)
        # Flash side.
        self.cs_n = Signal(reset=1)
        self.sck = Signal()
        self.dq_o = Signal(4)
        self.dq_oe = Signal(4)
        self.dq_i = Signal(4)

        # DQ0's level and enable, and the shared IO2/IO3 enable. DQ1 is
        # never driven; IO2/IO3's level is the constant 1.
        dq0 = Signal()
        oe0 = Signal(reset=1)
        oe23 = Signal(reset=1)
        self.comb += [
            self.dq_o.eq(Cat(dq0, Constant(0b111, 3))),
            self.dq_oe.eq(Cat(oe0, 0, oe23, oe23)),
        ]

        kind = Signal(2)
        quad = Signal()  # this transaction is a QREAD
        tx = Signal(32)  # command + address, MSB first; tx[31] is on DQ0
        txbits = Signal(6)  # rising edges still to send from tx
        dummy = Signal(4)  # dummy rising edges still to come
        nbytes = Signal(24)  # bytes not yet started
        units = Signal(3)  # units (bits or nibbles) left in the current byte
        timer = Signal(max=max(startup_cycles, cs_gap) + 1, reset=startup_cycles)
        polls = Signal(max=wip_polls + 1)
        is_quad_mode = Signal()
        read_cmd = Signal(8)
        unit_count = Signal(3)  # units per byte, minus one
        in_data = Signal()
        self.comb += [
            is_quad_mode.eq(self.mode == MODE_QUAD),
            read_cmd.eq(Mux(is_quad_mode, CMD_QREAD, CMD_READ)),
            unit_count.eq(Mux(quad, 1, 7)),
            in_data.eq((txbits == 0) & (dummy == 0)),
        ]

        # Capture pipeline: ``fire`` on each falling edge of the data phase,
        # ``fire_last`` on the one that shifts out the final unit of a byte;
        # the unit is in dq_i ``capture_delay`` cycles later.
        fire = Signal()
        fire_last = Signal()
        tag = [Signal(name=f"tag{i}") for i in range(capture_delay)]
        last = [Signal(name=f"last{i}") for i in range(capture_delay)]
        self.sync += [tag[0].eq(fire), last[0].eq(fire_last)]
        for i in range(1, capture_delay):
            self.sync += [tag[i].eq(tag[i - 1]), last[i].eq(last[i - 1])]
        pipe_busy = Signal()
        self.comb += pipe_busy.eq(Cat(*tag) != 0)
        rx = Signal(8)
        rx_next = Signal(8)
        # Quad: IO3..IO0 carry bits 7..4, then 3..0. Single: SO (DQ1), MSB first.
        self.comb += If(quad, rx_next.eq(Cat(self.dq_i, rx[:4]))).Else(
            rx_next.eq(Cat(self.dq_i[1], rx[:7]))
        )
        self.sync += [
            self.data_valid.eq(0),
            If(
                tag[-1],
                rx.eq(rx_next),
                If(
                    last[-1],
                    If(kind == _K_RDSR, self.status.eq(rx_next)).Elif(
                        kind == _K_READ, self.data.eq(rx_next), self.data_valid.eq(1)
                    ),
                ),
            ),
        ]

        def load(k, cmd, address, n, is_quad):
            """Set up one transaction: command (+ 24-bit address), n bytes."""
            return [
                NextValue(kind, k),
                NextValue(quad, is_quad),
                NextValue(tx, Cat(address, cmd) if address is not None else cmd << 24),
                NextValue(txbits, 8 if address is None else 32),
                NextValue(dummy, Mux(is_quad, QREAD_DUMMY, 0)),
                NextValue(nbytes, n),
                NextValue(units, 0),
                NextState("CS_LOW"),
            ]

        self.submodules.fsm = fsm = FSM(reset_state="BOOT")
        fsm.act(
            "BOOT",
            If(timer == 0, *load(_K_RSTEN, CMD_RSTEN, None, 0, 0)).Else(
                NextValue(timer, timer - 1)
            ),
        )
        fsm.act(
            "IDLE",
            self.idle.eq(1),
            If(
                self.start & (self.length != 0),
                *load(_K_READ, read_cmd, self.addr, self.length, is_quad_mode),
            ),
        )
        # CS falls with SCK low and the first bit on DQ0.
        fsm.act(
            "CS_LOW",
            NextValue(self.cs_n, 0),
            NextValue(dq0, tx[31]),
            NextState("RISE"),
        )
        fsm.act(
            "RISE",
            NextValue(self.sck, 1),
            If(txbits != 0, NextValue(txbits, txbits - 1)).Elif(
                dummy != 0, NextValue(dummy, dummy - 1)
            ),
            NextState("FALL"),
        )
        new_byte_ok = Signal()
        self.comb += new_byte_ok.eq((kind != _K_READ) | self.room)
        fsm.act(
            "FALL",
            If(
                ~in_data,
                # Command, address or dummy: next bit on DQ0. After the last
                # address bit of a QREAD, release DQ0, IO2 and IO3 for the
                # dummy and data phases.
                NextValue(self.sck, 0),
                NextValue(tx, tx << 1),
                NextValue(dq0, tx[30]),
                If(quad & (txbits == 0), NextValue(oe0, 0), NextValue(oe23, 0)),
                NextState("RISE"),
            )
            .Elif(
                (nbytes == 0) & (units == 0),
                # Nothing to read (RSTEN): SCK low, then CS high.
                NextValue(self.sck, 0),
                NextState("DRAIN"),
            )
            .Elif(
                units != 0,
                # The next unit of the current byte.
                NextValue(self.sck, 0),
                fire.eq(1),
                fire_last.eq(units == 1),
                NextValue(units, units - 1),
                If((nbytes == 0) & (units == 1), NextState("DRAIN")).Else(
                    NextState("RISE")
                ),
            )
            .Elif(
                new_byte_ok,
                # The first unit of a new byte.
                NextValue(self.sck, 0),
                fire.eq(1),
                NextValue(nbytes, nbytes - 1),
                NextValue(units, unit_count),
                NextState("RISE"),
            ),
            # else: no room for another byte; hold SCK high (the flash keeps
            # its output) until there is.
        )
        fsm.act(
            "DRAIN",
            If(
                ~pipe_busy,
                NextValue(self.cs_n, 1),
                NextValue(timer, cs_gap),
                NextState("GAP"),
            ),
        )
        # CS high (the guard re-drives all lines one cycle after the pad's CS
        # rises); restore our own drive, wait tSHSL, then decide what next.
        fsm.act(
            "GAP",
            NextValue(oe0, 1),
            NextValue(oe23, 1),
            NextValue(dq0, 0),
            If(timer != 0, NextValue(timer, timer - 1))
            .Elif(
                kind == _K_RSTEN,
                NextValue(polls, wip_polls),
                *load(_K_RDSR, CMD_RDSR, None, 1, 0),
            )
            .Elif(
                kind == _K_RDSR,
                If(
                    (self.status & SR_WIP) & (polls != 0),
                    NextValue(polls, polls - 1),
                    *load(_K_RDSR, CMD_RDSR, None, 1, 0),
                ).Else(
                    If(
                        (self.status & (SR_QE | SR_WIP)) == SR_QE,
                        NextValue(self.mode, MODE_QUAD),
                    ).Else(NextValue(self.mode, MODE_SINGLE)),
                    NextState("IDLE"),
                ),
            )
            .Else(NextState("IDLE")),
        )


class SpiFlashReader(Module):
    """The core in cd_sys plus the cd_user interface of the spiflash_rd ports.

    cd_user side (all registered or FIFO outputs):

    ``start``/``addr``/``length``  request, taken when ``start`` is high and
                                   ``ready`` is 1 (one request in flight)
    ``ready``                      the engine has probed the flash and no
                                   request is in flight (bytes of the last
                                   one may still be in the FIFO)
    ``data``/``valid``/``ack``     the byte stream, first-word-fall-through:
                                   ``data`` is the next byte while ``valid``;
                                   ``ack`` pops it
    ``mode``/``status``            MODE_* and the status register read at
                                   start-up

    The flash side (``cs_n`` ... ``dq_i``) is the core's, in cd_sys.
    """

    def __init__(self, fifo_depth=16, **core_args):
        self.submodules.core = core = SpiFlashReaderCore(**core_args)
        # Flash side, cd_sys.
        self.cs_n, self.sck = core.cs_n, core.sck
        self.dq_o, self.dq_oe, self.dq_i = core.dq_o, core.dq_oe, core.dq_i

        # cd_user side.
        self.start = Signal()
        self.addr = Signal(24)
        self.length = Signal(24)
        self.ready = Signal()
        self.data = Signal(8)
        self.valid = Signal()
        self.ack = Signal()
        self.mode = Signal(2)
        self.status = Signal(8)

        # Request: user registers, toggle handshake (as wb_cdc.py). The
        # payload is written in the same cd_user cycle the toggle flips and
        # read in cd_sys only after the flip has crossed two flops.
        req = Signal()
        done = Signal()
        req_sys = Signal()
        done_user = Signal()
        seen = Signal()
        addr_u = Signal(24)
        len_u = Signal(24)
        self.specials += [
            MultiReg(req, req_sys, "sys"),
            MultiReg(done, done_user, "user"),
            MultiReg(core.mode, self.mode, "user"),
            MultiReg(core.status, self.status, "user"),
        ]
        accept = Signal()
        self.comb += [
            self.ready.eq((self.mode != MODE_PROBING) & (done_user == req)),
            accept.eq(self.start & self.ready),
        ]
        self.sync.user += If(
            accept, req.eq(~req), addr_u.eq(self.addr), len_u.eq(self.length)
        )
        self.comb += [
            core.start.eq(core.idle & (req_sys != seen)),
            core.addr.eq(addr_u),
            core.length.eq(len_u),
        ]
        self.sync += [
            If(core.start, seen.eq(req_sys)),
            If(core.idle & ~core.start, done.eq(seen)),
        ]

        # Data: a small FIFO in cd_sys (room accounting for the bytes in
        # flight), then an asynchronous FIFO to cd_user.
        self.submodules.skid = skid = SyncFIFO(8, 8)
        self.submodules.cdc = cdc = ClockDomainsRenamer(
            {"write": "sys", "read": "user"}
        )(AsyncFIFO(8, fifo_depth))
        self.comb += [
            skid.din.eq(core.data),
            skid.we.eq(core.data_valid),
            core.room.eq(skid.level <= 5),
            cdc.din.eq(skid.dout),
            cdc.we.eq(skid.readable),
            skid.re.eq(cdc.writable),
            self.data.eq(cdc.dout),
            self.valid.eq(cdc.readable),
            cdc.re.eq(self.ack),
        ]
