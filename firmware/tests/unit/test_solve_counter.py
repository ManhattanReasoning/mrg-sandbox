"""Simulation tests for the opt-in FPSAT solve-cycle counter.

The harness is the real user-region path: a Wishbone master in cd_sys, the
WishboneCDC bridge, then (when the counter is on) SolveCycleCounter, then a
tiny dummy FPSAT entry in cd_user. The dummy implements just enough of the
register map v1 to drive the counter: CTRL (START/ABORT), STATUS
(BUSY/DONE/REJECTED) and a solve that takes a configurable number of design
cycles before setting DONE (or REJECTED). It answers words 10-11 with a
recognisable value, so a test can tell whether an access reached it, and a
passive monitor logs every access the entry acknowledges.

Requires migen (a toolchain dependency); skipped where it is not installed,
like test_wb_cdc.
"""

import pytest

pytest.importorskip("migen")

from migen import If, Module, Mux, Signal  # noqa: E402
from migen.sim import passive, run_simulation  # noqa: E402

from cloud_fpga_firmware.solve_counter import (  # noqa: E402
    CTRL_ABORT,
    CTRL_START,
    STATUS_DONE,
    STATUS_REJECTED,
    SolveCycleCounter,
)
from cloud_fpga_firmware.wb_cdc import WishboneCDC  # noqa: E402

ENTRY_WORD10 = 0xC0DE000A  # what the dummy entry itself answers for word 10
ENTRY_WORD11 = 0xC0DE000B


class _Bus:
    def __init__(self):
        self.cyc = Signal()
        self.stb = Signal()
        self.we = Signal()
        self.adr = Signal(9)
        self.dat_w = Signal(32)
        self.sel = Signal(4)
        self.dat_r = Signal(32)
        self.ack = Signal()


class _DummyEntry(Module):
    """Minimal FPSAT entry: a START runs a fixed-length 'solve'.

    ``solve_len`` design cycles after an accepted START, it sets DONE (or
    REJECTED when ``reject``). START is only effective when idle; ABORT wins
    and clears everything. Registered ack, one cycle after cyc & stb.
    """

    def __init__(self, bus, solve_len, reject=False):
        busy = Signal()
        done = Signal()
        rejected = Signal()
        timer = Signal(32)
        self.status = Signal(3)
        self.comb += self.status.eq(busy | (done << 1) | (rejected << 2))
        idle = Signal()
        self.comb += idle.eq(self.status == 0)

        req = Signal()
        self.comb += req.eq(bus.cyc & bus.stb & ~bus.ack)
        ctrl_w = Signal()
        self.comb += ctrl_w.eq(req & bus.we & (bus.adr == 0))

        self.sync.user += [
            bus.ack.eq(req),
            bus.dat_r.eq(
                Mux(bus.adr == 1, self.status,
                    Mux(bus.adr == 10, ENTRY_WORD10,
                        Mux(bus.adr == 11, ENTRY_WORD11, 0)))
            ),
            If(
                ctrl_w & bus.dat_w[1],  # ABORT wins
                busy.eq(0), done.eq(0), rejected.eq(0),
            ).Elif(
                ctrl_w & bus.dat_w[0] & idle,
                busy.eq(1), timer.eq(solve_len),
            ).Elif(
                busy,
                If(
                    timer == 0,
                    busy.eq(0),
                    done.eq(int(not reject)),
                    rejected.eq(int(reject)),
                ).Else(timer.eq(timer - 1)),
            ),
        ]


class _Harness(Module):
    def __init__(self, counter, solve_len, reject=False):
        self.sys_bus = _Bus()
        user_bus = _Bus()
        self.submodules.cdc = WishboneCDC(self.sys_bus, user_bus)
        if counter:
            self.entry_bus = _Bus()
            self.submodules.counter = SolveCycleCounter(user_bus, self.entry_bus)
        else:
            self.entry_bus = user_bus
            self.counter = None
        self.submodules.entry = _DummyEntry(self.entry_bus, solve_len, reject)


def _access(bus, adr, value=None):
    yield bus.adr.eq(adr)
    yield bus.sel.eq(0xF)
    yield bus.we.eq(value is not None)
    if value is not None:
        yield bus.dat_w.eq(value)
    yield bus.cyc.eq(1)
    yield bus.stb.eq(1)
    yield
    while not (yield bus.ack):
        yield
    data = yield bus.dat_r
    yield bus.cyc.eq(0)
    yield bus.stb.eq(0)
    yield bus.we.eq(0)
    yield
    return data


def _write(bus, adr, value):
    yield from _access(bus, adr, value)


def _read(bus, adr):
    return (yield from _access(bus, adr))


def _cycles(bus):
    """64-bit read with the HI, LO, HI retry of register map section 3.8."""
    while True:
        hi = yield from _read(bus, 11)
        lo = yield from _read(bus, 10)
        if (yield from _read(bus, 11)) == hi:
            return (hi << 32) | lo


def _wait_status(bus, mask, limit=100_000):
    for _ in range(limit):
        status = yield from _read(bus, 1)
        if status & mask:
            return status
    raise AssertionError("STATUS never showed the expected bit")


def _wait(n):
    for _ in range(n):
        yield


def _run(harness, stimulus, sys_period, user_period):
    log = []  # (adr, we, dat_w) of every access the entry acknowledged

    @passive
    def monitor():
        eb = harness.entry_bus
        while True:
            if (yield eb.ack):
                log.append(((yield eb.adr), (yield eb.we), (yield eb.dat_w)))
            yield

    run_simulation(
        harness,
        {"sys": stimulus(), "user": monitor()},
        clocks={"sys": sys_period, "user": user_period},
    )
    return log


CLOCKS = pytest.mark.parametrize(
    ("sys_period", "user_period"),
    [
        (20, 4),   # 50 MHz control plane, 250 MHz design clock
        (20, 20),  # matched
        (20, 33),  # design clock slower than the control plane
    ],
)

# Wrapper detection delay: the counter starts when the entry acks the START
# write and stops on the first wrapper STATUS read showing DONE, so it is the
# solve length plus a few design cycles (never more than one poll round trip
# plus the start/ack skew).
SLACK = 8


@CLOCKS
def test_counts_from_start_to_done_and_holds(sys_period, user_period):
    n = 300
    h = _Harness(counter=True, solve_len=n)
    seen = {}

    def stimulus():
        bus = h.sys_bus
        assert (yield from _cycles(bus)) == 0  # out of reset
        yield from _write(bus, 0, CTRL_START)
        yield from _wait_status(bus, STATUS_DONE)
        yield from _wait(50)  # let the wrapper's own poll catch up
        first = yield from _cycles(bus)
        yield from _wait(200)
        seen["first"] = first
        seen["later"] = yield from _cycles(bus)
        # START while DONE is not accepted (section 3.1/9): value unchanged.
        yield from _write(bus, 0, CTRL_START)
        yield from _wait(100)
        seen["after_ignored_start"] = yield from _cycles(bus)

    log = _run(h, stimulus, sys_period, user_period)
    assert n <= seen["first"] <= n + SLACK, seen
    assert seen["later"] == seen["first"]
    assert seen["after_ignored_start"] == seen["first"]
    # The entry never saw words 10-11, and every write it saw was a host one.
    assert not [a for a in log if a[0] in (10, 11)]
    assert [a for a in log if a[1]] == [(0, 1, CTRL_START), (0, 1, CTRL_START)]
    # Wrapper-originated traffic is STATUS reads only.
    assert {a[0] for a in log if not a[1]} == {1}


@CLOCKS
def test_rejected_stops_the_counter(sys_period, user_period):
    n = 200
    h = _Harness(counter=True, solve_len=n, reject=True)
    seen = {}

    def stimulus():
        bus = h.sys_bus
        yield from _write(bus, 0, CTRL_START)
        yield from _wait_status(bus, STATUS_REJECTED)
        yield from _wait(50)
        seen["a"] = yield from _cycles(bus)
        yield from _wait(300)
        seen["b"] = yield from _cycles(bus)

    _run(h, stimulus, sys_period, user_period)
    assert n <= seen["a"] <= n + SLACK, seen
    assert seen["b"] == seen["a"]


@CLOCKS
def test_abort_stops_then_next_start_resets(sys_period, user_period):
    h = _Harness(counter=True, solve_len=1_000_000)  # never finishes on its own
    seen = {}

    def stimulus():
        bus = h.sys_bus
        yield from _write(bus, 0, CTRL_START)
        yield from _wait(100)
        running_a = yield from _cycles(bus)
        yield from _wait(100)
        running_b = yield from _cycles(bus)
        seen["running"] = (running_a, running_b)
        yield from _write(bus, 0, CTRL_ABORT)
        seen["stopped"] = yield from _cycles(bus)
        yield from _wait(300)
        seen["held"] = yield from _cycles(bus)
        # ABORT and START together: ABORT wins, so no restart.
        yield from _write(bus, 0, CTRL_START | CTRL_ABORT)
        yield from _wait(100)
        seen["both"] = yield from _cycles(bus)
        # A fresh START from idle clears and restarts.
        yield from _wait(20)
        yield from _write(bus, 0, CTRL_START)
        seen["restarted"] = yield from _cycles(bus)
        yield from _write(bus, 0, CTRL_ABORT)

    _run(h, stimulus, sys_period, user_period)
    a, b = seen["running"]
    assert 0 < a < b, seen  # counting while BUSY
    assert seen["stopped"] >= b
    assert seen["held"] == seen["stopped"]
    assert seen["both"] == seen["stopped"]
    assert 0 < seen["restarted"] < a, seen


@CLOCKS
def test_words_10_11_are_not_forwarded_and_writes_are_ignored(
    sys_period, user_period
):
    h = _Harness(counter=True, solve_len=50)
    seen = {}

    def stimulus():
        bus = h.sys_bus
        yield from _write(bus, 10, 0xFFFFFFFF)
        yield from _write(bus, 11, 0xFFFFFFFF)
        lo = yield from _read(bus, 10)
        hi = yield from _read(bus, 11)
        seen["idle"] = (lo, hi)
        yield from _write(bus, 0, CTRL_START)
        yield from _wait_status(bus, STATUS_DONE)
        yield from _wait(50)
        before = yield from _cycles(bus)
        yield from _write(bus, 10, 0x12345678)
        yield from _write(bus, 11, 0x9ABCDEF0)
        after = yield from _cycles(bus)
        seen["kept"] = (before, after)

    log = _run(h, stimulus, sys_period, user_period)
    assert seen["idle"] == (0, 0)
    assert seen["kept"][0] == seen["kept"][1] != 0
    assert not [a for a in log if a[0] in (10, 11)]


@CLOCKS
def test_off_mode_forwards_words_10_11_unchanged(sys_period, user_period):
    h = _Harness(counter=False, solve_len=50)
    seen = {}

    def stimulus():
        bus = h.sys_bus
        yield from _write(bus, 10, 0x11111111)
        seen["r10"] = yield from _read(bus, 10)
        seen["r11"] = yield from _read(bus, 11)
        yield from _wait(100)

    log = _run(h, stimulus, sys_period, user_period)
    assert seen["r10"] == ENTRY_WORD10
    assert seen["r11"] == ENTRY_WORD11
    # Exactly the host's three accesses, nothing injected.
    assert log == [(10, 1, 0x11111111), (10, 0, 0x11111111), (11, 0, 0x11111111)]


def test_split_counter_carries_exactly():
    """The registered lo -> hi carry is exact, including a stop at the wrap.

    Uses 4-bit halves (wraps every 16 cycles) so the carry is exercised many
    times, over enough solve lengths that the counter stops at every
    low-half value, including all-ones (where a carry that ignored
    ``running`` would keep bumping the high half after the stop). Each
    stopped value must hold, and equal the 32-bit-halves count of the same
    run.
    """
    stopped_lo = set()
    for solve_len in range(40, 100):
        results = {}
        for half in (4, 32):
            h = _NarrowHarness(solve_len, half)

            def stimulus(h=h, half=half):
                bus = h.sys_bus
                yield from _write(bus, 0, CTRL_START)
                yield from _wait_status(bus, STATUS_DONE)
                yield from _wait(50)
                first = yield h.counter.cycles
                yield from _wait(100)
                results[half] = (first, (yield h.counter.cycles))

            _run(h, stimulus, 20, 4)
        (a4, b4), (a32, b32) = results[4], results[32]
        assert a4 == b4 == a32 == b32, (solve_len, results)
        stopped_lo.add(a4 & 0xF)
    assert 0xF in stopped_lo, stopped_lo


class _NarrowHarness(_Harness):
    def __init__(self, solve_len, half):
        Module.__init__(self)
        self.sys_bus = _Bus()
        user_bus = _Bus()
        self.submodules.cdc = WishboneCDC(self.sys_bus, user_bus)
        self.entry_bus = _Bus()
        self.submodules.counter = SolveCycleCounter(
            user_bus, self.entry_bus, half_width=half
        )
        self.submodules.entry = _DummyEntry(self.entry_bus, solve_len)


@pytest.mark.parametrize("on", [False, True])
def test_soc_wrapper_inserts_the_counter_only_when_asked(on):
    """UserDesignWrapper: off, user_design hangs straight off the CDC."""
    pytest.importorskip("litex")
    from migen.fhdl.specials import Instance

    from cloud_fpga_firmware.soc import UserDesignWrapper

    w = UserDesignWrapper(solve_cycle_counter=on)
    assert hasattr(w, "solve_counter") == on
    assert (w.entry_bus is w.user_bus) == (not on)
    inst = next(s for s in w.get_fragment().specials if isinstance(s, Instance))
    ports = {i.name: i.expr for i in inst.items if hasattr(i, "name")}
    assert ports["wb_cyc"] is w.entry_bus.cyc
    assert ports["wb_ack"] is w.entry_bus.ack
