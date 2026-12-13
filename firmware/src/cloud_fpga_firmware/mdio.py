"""LAN8720A bring-up and link monitor in gateware: sw/phy.h without a CPU.

The CPU firmware runs ``phy_init()`` once at boot (sw/phy.h). The Etherbone
platform has no CPU, so ``PhyBringUp`` does the same steps in a state
machine and then keeps watching the link:

  1. Find the PHY: ID1 (reg 2) == 0x0007, address 1 first, then 0..31.
     No PHY: report ``no PHY`` and look again every ``rescan_s``.
  2. Read BMCR (0) and the SMSC mode register (18). If auto-negotiation is
     off and neither read is all-ones (``phy_mode_fix``): write
     reg 18 = mode | 0x00E0 (MODE = 111), write BMCR = 0x8000 (soft reset,
     which reloads the mode), then read BMSR twice (the link bit latches
     low) until the link is up or ``link_wait_s`` has passed.
  3. Forever, every ``poll_s``: BMSR twice, reg 31 (speed), BMCR and reg 18,
     and publish them.

``link_state`` uses phy.h's PHY_STATE_* layout, so the host can hand it out
as INFO word 4 unchanged: bits 2:0 speed code (1 = 10 half, 5 = 10 full,
2 = 100 half, 6 = 100 full, 0 = unknown), bit 3 link up, bit 4 the fix was
applied at this boot, bit 5 no PHY answered, bits 12:8 PHY address. Unlike
the firmware's boot snapshot it is live. ``regs_boot`` holds reg 18 << 16 |
BMCR as first read (before any fix) and ``regs_live`` the same pair from the
latest poll: after a fix from a power-cycled board they go from
0x6001_0000-ish (MODE 000, AN off) to MODE 111 with BMCR AN on.

MDC is ``clk_freq / (2 * half)``: 1.25 MHz at 50 MHz (the LAN8720A allows
2.5 MHz). The master changes MDIO after MDC falls and samples it just before
MDC rises, a full low half after the PHY drove it (the PHY's output delay is
at most 300 ns).

Imports only migen; the tristate buffer is the SoC's (``o``, ``oe``, ``i``).
"""

from migen import FSM, Cat, Constant, If, Module, NextState, NextValue, Signal

PHY_ID1_SMSC = 0x0007
REG_BMCR, REG_BMSR, REG_ID1, REG_MODE, REG_SPECIAL = 0, 1, 2, 18, 31
BMCR_ANEN = 0x1000
BMCR_RESET = 0x8000
MODE_ALL = 0x00E0
STATE_LINK = 1 << 3
STATE_FIXED = 1 << 4
STATE_NO_PHY = 1 << 5


class MDIOMaster(Module):
    """One clause-22 MDIO frame per ``start`` pulse (64 MDC periods).

    Frame, most significant bit first: 32 preamble ones, ST = 01,
    OP = 10 (read) or 01 (write), PHYAD[4:0], REGAD[4:0], TA, DATA[15:0].
    On a read the master releases MDIO for TA and DATA.
    """

    def __init__(self, half):
        if half < 2:
            raise ValueError("half must be >= 2 clock cycles")
        self.start = Signal()
        self.read = Signal()
        self.phyad = Signal(5)
        self.reg = Signal(5)
        self.wdata = Signal(16)
        self.busy = Signal()
        self.rdata = Signal(16)
        # Pins.
        self.mdc = Signal()
        self.o = Signal()
        self.oe = Signal()
        self.i = Signal()

        shreg = Signal(64)
        bit = Signal(7)
        div = Signal(max=half + 1)
        high = Signal()  # MDC is in its high half
        is_read = Signal()

        self.comb += [
            self.o.eq(shreg[63]),
            self.oe.eq(self.busy & ~(is_read & (bit >= 46))),
        ]
        self.sync += [
            If(
                ~self.busy,
                self.mdc.eq(0),
                If(
                    self.start,
                    self.busy.eq(1),
                    is_read.eq(self.read),
                    bit.eq(0),
                    div.eq(0),
                    high.eq(0),
                    # Cat() puts its first argument in the low bits; the
                    # frame goes out from bit 63 down.
                    shreg.eq(
                        Cat(
                            self.wdata,  # [15:0]  data (ignored on read)
                            Constant(0b10, 2),  # [17:16] TA "10" (bit 17 first)
                            self.reg,  # [22:18]
                            self.phyad,  # [27:23]
                            Cat(
                                ~self.read, self.read
                            ),  # [29:28] OP: read "10", write "01"
                            Constant(0b01, 2),  # [31:30] ST "01" (bit 31 first)
                            Constant(0xFFFFFFFF, 32),  # [63:32] preamble
                        )
                    ),
                ),
            ).Else(
                div.eq(div + 1),
                If(
                    div == half - 1,
                    div.eq(0),
                    high.eq(~high),
                    If(
                        ~high,
                        # End of the low half: sample, then raise MDC.
                        self.mdc.eq(1),
                        If(
                            is_read & (bit >= 48),
                            self.rdata.eq(Cat(self.i, self.rdata[:15])),
                        ),
                    ).Else(
                        # End of the high half: lower MDC, next bit.
                        self.mdc.eq(0),
                        shreg.eq(Cat(Constant(0, 1), shreg[:63])),
                        bit.eq(bit + 1),
                        If(bit == 63, self.busy.eq(0)),
                    ),
                ),
            ),
        ]


def _cycles(seconds, clk_freq):
    return max(1, int(seconds * clk_freq))


class PhyBringUp(Module):
    """``phy_init()`` at power-up, then a live link monitor.

    Args:
        clk_freq: the module's clock (Hz).
        mdc_hz: MDC frequency (rounded down to clk_freq / even divider).
        link_wait_s / poll_s / rescan_s: the 3 s link wait after a fix, the
            poll period and the no-PHY rescan period. Tests pass small
            values (the ``*_cycles`` overrides) to keep simulations short.
    """

    def __init__(
        self,
        clk_freq,
        mdc_hz=1.25e6,
        link_wait_s=3.0,
        poll_s=0.1,
        rescan_s=1.0,
        half=None,
        link_wait_cycles=None,
        poll_cycles=None,
        rescan_cycles=None,
    ):
        if half is None:
            half = max(2, int(clk_freq / (2 * mdc_hz)))
        wait_cycles = link_wait_cycles or _cycles(link_wait_s, clk_freq)
        poll_cycles = poll_cycles or _cycles(poll_s, clk_freq)
        rescan_cycles = rescan_cycles or _cycles(rescan_s, clk_freq)

        self.submodules.m = m = MDIOMaster(half)
        self.mdc, self.o, self.oe, self.i = m.mdc, m.o, m.oe, m.i

        self.link_state = Signal(32)
        self.regs_boot = Signal(32)  # reg 18 << 16 | BMCR, as first read
        self.regs_live = Signal(32)  # reg 18 << 16 | BMCR, latest poll
        self.link_up = Signal()

        addr = Signal(5, reset=1)
        scanning = Signal()
        bmcr = Signal(16)
        mode = Signal(16)
        fixed = Signal()
        link = Signal()
        speed = Signal(3)
        timer = Signal(max=max(wait_cycles, poll_cycles, rescan_cycles) + 2)
        timer_clear = Signal()
        timer_max = 2 ** len(timer) - 1
        self.sync += If(timer_clear, timer.eq(0)).Elif(
            timer != timer_max, timer.eq(timer + 1)
        )

        self.comb += self.link_up.eq(self.link_state[3])

        self.submodules.fsm = fsm = FSM(reset_state="FIND")

        def step(name, read, reg, data, after):
            """Issue one frame in ``name``, then run ``after`` once it is done."""
            fsm.act(
                name,
                m.start.eq(1),
                m.read.eq(read),
                m.phyad.eq(addr),
                m.reg.eq(reg),
                m.wdata.eq(data),
                NextState(name + "_WAIT"),
            )
            fsm.act(name + "_WAIT", If(~m.busy, *after))

        # 1. Find the PHY: address 1, then 0..31 (1 again is harmless).
        step(
            "FIND",
            1,
            REG_ID1,
            0,
            [
                If(m.rdata == PHY_ID1_SMSC, NextState("BMCR"))
                .Elif(
                    ~scanning,
                    NextValue(scanning, 1),
                    NextValue(addr, 0),
                    NextState("FIND"),
                )
                .Elif(addr == 31, NextState("NO_PHY"))
                .Else(NextValue(addr, addr + 1), NextState("FIND")),
            ],
        )
        fsm.act(
            "NO_PHY",
            NextValue(self.link_state, STATE_NO_PHY),
            timer_clear.eq(1),
            NextState("NO_PHY_SLEEP"),
        )
        fsm.act(
            "NO_PHY_SLEEP",
            If(
                timer >= rescan_cycles,
                NextValue(addr, 1),
                NextValue(scanning, 0),
                NextState("FIND"),
            ),
        )

        # 2. phy_mode_fix(): read BMCR and reg 18, fix if AN is off.
        step("BMCR", 1, REG_BMCR, 0, [NextValue(bmcr, m.rdata), NextState("MODE")])
        step(
            "MODE",
            1,
            REG_MODE,
            0,
            [
                NextValue(mode, m.rdata),
                NextValue(self.regs_boot, Cat(bmcr, m.rdata)),
                If(
                    (bmcr != 0xFFFF) & (m.rdata != 0xFFFF) & ~bmcr[12],
                    NextState("FIX_MODE"),
                ).Else(NextState("POLL_A")),
            ],
        )
        step("FIX_MODE", 0, REG_MODE, mode | MODE_ALL, [NextState("FIX_RESET")])
        step(
            "FIX_RESET",
            0,
            REG_BMCR,
            BMCR_RESET,
            [
                NextValue(fixed, 1),
                timer_clear.eq(1),
                NextState("LINKWAIT_A"),
            ],
        )
        step("LINKWAIT_A", 1, REG_BMSR, 0, [NextState("LINKWAIT_B")])
        step(
            "LINKWAIT_B",
            1,
            REG_BMSR,
            0,
            [
                If(m.rdata[2] | (timer >= wait_cycles), NextState("POLL_A")).Else(
                    NextState("LINKWAIT_A")
                ),
            ],
        )

        # 3. Poll: BMSR twice, reg 31, BMCR, reg 18; publish; sleep.
        step("POLL_A", 1, REG_BMSR, 0, [NextState("POLL_B")])
        step(
            "POLL_B",
            1,
            REG_BMSR,
            0,
            [NextValue(link, m.rdata[2]), NextState("POLL_SPEED")],
        )
        s = Signal(3)
        self.comb += s.eq(m.rdata[2:5])
        step(
            "POLL_SPEED",
            1,
            REG_SPECIAL,
            0,
            [
                NextValue(speed, ((s == 1) | (s == 2) | (s == 5) | (s == 6)) * s),
                NextState("POLL_BMCR"),
            ],
        )
        step(
            "POLL_BMCR",
            1,
            REG_BMCR,
            0,
            [NextValue(bmcr, m.rdata), NextState("POLL_MODE")],
        )
        step(
            "POLL_MODE",
            1,
            REG_MODE,
            0,
            [
                NextValue(self.regs_live, Cat(bmcr, m.rdata)),
                NextValue(
                    self.link_state, Cat(speed, link, fixed, Constant(0, 3), addr)
                ),
                timer_clear.eq(1),
                NextState("SLEEP"),
            ],
        )
        fsm.act("SLEEP", If(timer >= poll_cycles, NextState("POLL_A")))
