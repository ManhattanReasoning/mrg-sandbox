"""Simulation tests for the gateware PHY bring-up (mdio.py) against a LAN8720A
register model, mirroring tests/unit/native/test_phy.py for sw/phy.h.

The model decodes clause-22 frames bit by bit on MDC's rising edges (it
checks the preamble and ST), answers reads on MDIO after the rising edge
like the real PHY, and models what matters for phy_init():

* MODE straps 000 at power-up: BMCR 0x0000 (auto-negotiation off), reg 18
  0x6000 | MODE << 5 | PHYAD, reg 31 speed code 1 (10 half);
* a soft reset (BMCR bit 15) reloads the mode from reg 18; MODE = 111 turns
  auto-negotiation on (BMCR 0x3100) and the link comes up at 100 full
  (reg 31 speed code 6) after ``link_delay`` cycles, or never;
* BMSR's link bit latches low until read;
* no PHY: nothing drives MDIO, the pull-up reads all ones.

Short timings (MDC = clk / 4, short waits) keep the runs fast; one test runs
the real 1.25 MHz divider.
"""

import pytest

pytest.importorskip("migen")

from migen import Module  # noqa: E402
from migen.sim import passive, run_simulation  # noqa: E402

from cloud_fpga_firmware.mdio import PhyBringUp  # noqa: E402

FAST = dict(half=2, link_wait_cycles=6000, poll_cycles=3000, rescan_cycles=8000)


class Lan8720:
    """Register-level LAN8720A behind an MDIO decoder (a passive generator)."""

    def __init__(
        self, addr=1, present=True, an_on=False, link_delay=1500, link_ever=True
    ):
        self.addr = addr
        self.present = present
        self.link_delay = link_delay
        self.link_ever = link_ever
        self.mode = 0b111 if an_on else 0b000
        self.reg18 = 0x6000 | (self.mode << 5) | addr
        self.bmcr = 0x3100 if an_on else 0x0000
        self.link_at = 0 if an_on else None  # cycle the link comes up
        self.forced_down = False
        self.latched = 0
        self.cycle = 0
        self.writes = []  # (reg, value)
        self.reads = []  # (addr, reg)
        self.frames = 0

    def link(self):
        return (
            self.link_at is not None
            and self.cycle >= self.link_at
            and not self.forced_down
        )

    def read_reg(self, reg):
        if reg == 0:
            return self.bmcr
        if reg == 1:
            v = 0x7809 | (self.latched << 2)
            self.latched = int(self.link())
            return v
        if reg == 2:
            return 0x0007
        if reg == 3:
            return 0xC0F1
        if reg == 18:
            return self.reg18
        if reg == 31:
            if self.bmcr & 0x1000:
                return 0x1058 if self.link() else 0x0040
            return 0x0044
        return 0

    def write_reg(self, reg, value):
        self.writes.append((reg, value))
        if reg == 18:
            self.reg18 = value
        elif reg == 0:
            if value & 0x8000:
                # Soft reset: reload the mode from reg 18.
                self.mode = (self.reg18 >> 5) & 7
                self.latched = 0
                if self.mode == 0b111:
                    self.bmcr = 0x3100
                    self.link_at = (
                        self.cycle + self.link_delay if self.link_ever else None
                    )
                else:
                    self.bmcr = 0x0000
            else:
                self.bmcr = value

    @passive
    def run(self, m):
        prev = 0
        ones = 0
        state = "idle"
        bits = []
        drive = None  # list of bits still to drive, one per rising edge
        out = 1
        while True:
            self.cycle += 1
            mdc = yield m.mdc
            o = yield m.o
            oe = yield m.oe
            if mdc and not prev:
                master_bit = o if oe else out
                if state == "idle":
                    if master_bit:
                        ones += 1
                    elif ones >= 32:
                        state, ones = "st", 0
                    else:
                        ones = 0
                elif state == "st":
                    assert master_bit == 1, "ST must be 01"
                    state, bits = "hdr", []
                elif state == "hdr":
                    bits.append(master_bit)
                    if len(bits) == 12:
                        op = bits[0] << 1 | bits[1]
                        phyad = int("".join(map(str, bits[2:7])), 2)
                        reg = int("".join(map(str, bits[7:12])), 2)
                        assert op in (0b10, 0b01), f"bad OP {op:02b}"
                        mine = self.present and phyad == self.addr
                        self.frames += 1
                        if op == 0b10:
                            self.reads.append((phyad, reg))
                            if mine:
                                value = self.read_reg(reg)
                                # TA (Z then 0), then 16 data bits; each
                                # driven after the previous rising edge.
                                drive = [None, 0] + [
                                    (value >> (15 - i)) & 1 for i in range(16)
                                ]
                                state = "read"
                            else:
                                state, bits = "skip", 18
                        else:
                            state, bits, wreg, wmine = "write", [], reg, mine
                elif state == "read":
                    drive.pop(0)
                    if not drive:
                        state, drive, out, ones = "idle", None, 1, 0
                elif state == "write":
                    bits.append(master_bit)
                    if len(bits) == 18:
                        assert bits[:2] == [1, 0], "write TA must be 10"
                        if wmine:
                            self.write_reg(wreg, int("".join(map(str, bits[2:])), 2))
                        state, ones = "idle", 0
                elif state == "skip":
                    bits -= 1
                    if bits == 0:
                        state, ones = "idle", 0
                if state == "read" and drive:
                    out = 1 if drive[0] is None else drive[0]
                elif state != "read":
                    out = 1
            prev = mdc
            # What the master sees: the PHY's bit while it drives, else the
            # master's own output, else the pull-up.
            yield m.i.eq(out if state == "read" else (o if oe else 1))
            yield


class _DUT(Module):
    def __init__(self, **kw):
        self.submodules.phy = PhyBringUp(50e6, **kw)


def _run(model, cycles, **kw):
    dut = _DUT(**{**FAST, **kw})
    seen = []

    def watch():
        for _ in range(cycles):
            seen.append((yield dut.phy.link_state))
            yield

    run_simulation(dut, [model.run(dut.phy), watch()])
    return dut, seen


def _state(speed, link, fixed, addr, no_phy=0):
    return speed | link << 3 | fixed << 4 | no_phy << 5 | addr << 8


def test_mode_000_power_up_gets_fixed_to_100_full():
    model = Lan8720(addr=1, an_on=False, link_delay=1500)
    _, seen = _run(model, 30000)
    assert model.writes == [(18, 0x60E1), (0, 0x8000)]
    assert seen[-1] == _state(6, 1, 1, 1)
    # Nothing is published before the first full poll.
    assert seen[0] == 0


def test_mode_000_registers_visible_before_and_after():
    model = Lan8720(addr=1, an_on=False, link_delay=1500)
    dut = _DUT(**FAST)
    got = {}

    def watch():
        for _ in range(30000):
            yield
        got["boot"] = yield dut.phy.regs_boot
        got["live"] = yield dut.phy.regs_live

    run_simulation(dut, [model.run(dut.phy), watch()])
    assert got["boot"] == 0x6001 << 16 | 0x0000
    assert got["live"] == 0x60E1 << 16 | 0x3100


def test_autoneg_already_on_changes_nothing():
    model = Lan8720(addr=1, an_on=True)
    _, seen = _run(model, 20000)
    assert model.writes == []
    assert seen[-1] == _state(6, 1, 0, 1)


def test_no_phy_reports_no_phy_and_keeps_looking():
    model = Lan8720(present=False)
    _, seen = _run(model, 60000)
    assert seen[-1] == _state(0, 0, 0, 0, no_phy=1)
    assert model.writes == []
    # Address 1, then 0..31 (33 reads), at least twice (the rescan).
    ids = [r for r in model.reads if r[1] == 2]
    assert ids[:33] == [(1, 2)] + [(a, 2) for a in range(32)]
    assert len(ids) >= 66


def test_link_timeout_reports_fixed_without_link():
    model = Lan8720(addr=1, an_on=False, link_ever=False)
    dut = _DUT(**FAST)
    first_publish = []

    def watch():
        for cycle in range(40000):
            s = yield dut.phy.link_state
            if s and not first_publish:
                first_publish.append((cycle, s))
            yield

    run_simulation(dut, [model.run(dut.phy), watch()])
    assert model.writes == [(18, 0x60E1), (0, 0x8000)]
    cycle, state = first_publish[0]
    assert state == _state(0, 0, 1, 1)
    # It waited out the link timeout first (FAST link_wait_cycles = 6000).
    assert cycle > 6000


def test_phy_at_another_address_is_found():
    model = Lan8720(addr=3, an_on=True)
    _, seen = _run(model, 30000)
    assert seen[-1] == _state(6, 1, 0, 3)


def test_link_state_is_live():
    model = Lan8720(addr=1, an_on=True)
    dut = _DUT(**FAST)
    trace = {}

    def script():
        for _ in range(12000):
            yield
        trace["up"] = yield dut.phy.link_state
        model.forced_down = True
        for _ in range(12000):
            yield
        trace["down"] = yield dut.phy.link_state
        model.forced_down = False
        for _ in range(12000):
            yield
        trace["again"] = yield dut.phy.link_state

    run_simulation(dut, [model.run(dut.phy), script()])
    assert trace["up"] == _state(6, 1, 0, 1)
    assert trace["down"] & (1 << 3) == 0
    assert trace["again"] == _state(6, 1, 0, 1)


def test_real_mdc_divider():
    """At 50 MHz the default divider gives MDC = 1.25 MHz (40 cycles per
    period) and the model still decodes every frame."""
    model = Lan8720(addr=1, an_on=True)
    dut = _DUT(link_wait_cycles=6000, poll_cycles=3000, rescan_cycles=8000)
    edges = []

    def watch():
        prev = 0
        for cycle in range(64 * 40 * 7):
            mdc = yield dut.phy.mdc
            if mdc and not prev:
                edges.append(cycle)
            prev = mdc
            yield

    run_simulation(dut, [model.run(dut.phy), watch()])
    periods = [b - a for a, b in zip(edges, edges[1:])]
    # 40 cycles within a frame; a frame boundary only ever adds a few.
    assert min(periods) == 40
    assert sum(p == 40 for p in periods) >= 63 * 6
    # ID, BMCR, reg 18, BMSR, BMSR, reg 31: all decoded at address 1.
    assert model.reads[:6] == [(1, 2), (1, 0), (1, 18), (1, 1), (1, 1), (1, 31)]
