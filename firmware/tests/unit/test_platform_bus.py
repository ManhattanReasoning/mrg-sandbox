"""Simulation tests for the Etherbone platform's bus and status block
(platform_bus.py, status.py): decoding, SEQ, counters, and a user design
that never acks (timeout, stalled flag, fast refusals, recovery).
"""

import pytest

pytest.importorskip("migen")

from migen import Array, If, Module, Signal  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from cloud_fpga_firmware import status as st  # noqa: E402
from cloud_fpga_firmware.memmap import STATUS_BASE, USER_BASE  # noqa: E402
from cloud_fpga_firmware.platform_bus import PlatformBus, Region  # noqa: E402
from cloud_fpga_firmware.wb_cdc import WishboneCDC  # noqa: E402

TIMEOUT = 200


class _Bus:
    def __init__(self, adr_width):
        self.cyc = Signal()
        self.stb = Signal()
        self.we = Signal()
        self.adr = Signal(adr_width)
        self.dat_w = Signal(32)
        self.sel = Signal(4)
        self.dat_r = Signal(32)
        self.ack = Signal()


class _DUT(Module):
    """Master -> PlatformBus -> {user (WishboneCDC -> register file in
    cd_user, which can be told to stop acking), status block}."""

    def __init__(self):
        self.master = _Bus(30)
        sys_user = _Bus(9)
        self.user = user = _Bus(9)
        self.submodules.cdc = WishboneCDC(sys_user, user)
        self.hang = Signal()  # user design stops acking while set
        regs = Array(Signal(32) for _ in range(8))
        self.sync.user += [
            user.ack.eq(0),
            If(
                user.cyc & user.stb & ~user.ack & ~self.hang,
                If(user.we, regs[user.adr[:3]].eq(user.dat_w)),
                user.dat_r.eq(regs[user.adr[:3]]),
                user.ack.eq(1),
            ),
        ]
        st_bus = _Bus(4)
        self.submodules.bus = PlatformBus(
            self.master,
            [
                Region("user", USER_BASE, 0x800, sys_user, busy=self.cdc.busy),
                Region("status", STATUS_BASE, 0x40, st_bus),
            ],
            timeout_cycles=TIMEOUT,
        )
        self.link = Signal(32, reset=0x10E)
        self.submodules.status = st.StatusBlock(
            st_bus,
            1_000_000,
            link_state=self.link,
            identity_ok=1,
            identity_done=1,
            user_timeouts=self.bus.timeouts,
            user_stalled=self.bus.stalled,
            bus_errors=self.bus.errors,
            records=Signal(32, reset=77),
        )


def _access(m, byte_addr, value=None):
    """One classic Wishbone access; returns (data, cycles until ack)."""
    yield m.adr.eq(byte_addr >> 2)
    yield m.we.eq(value is not None)
    yield m.dat_w.eq(value or 0)
    yield m.sel.eq(0xF)
    yield m.cyc.eq(1)
    yield m.stb.eq(1)
    yield
    n = 1
    while not (yield m.ack):
        yield
        n += 1
    data = yield m.dat_r
    yield m.cyc.eq(0)
    yield m.stb.eq(0)
    yield m.we.eq(0)
    yield
    return data, n


def _run(script):
    dut = _DUT()
    out = {}
    run_simulation(
        dut,
        script(dut, out),
        clocks={"sys": 10, "user": 14},
    )
    return out


def _status(word):
    return STATUS_BASE + 4 * word


def test_status_constants_and_seq():
    def script(dut, out):
        m = dut.master
        out["magic"], _ = yield from _access(m, _status(st.W_MAGIC))
        out["version"], _ = yield from _access(m, _status(st.W_VERSION))
        out["link"], _ = yield from _access(m, _status(st.W_LINK))
        out["ident"], _ = yield from _access(m, _status(st.W_IDENTITY))
        out["records"], _ = yield from _access(m, _status(st.W_RECORDS))
        yield from _access(m, _status(st.W_SEQ), 0x12345678)
        out["seq"], _ = yield from _access(m, _status(st.W_SEQ))
        yield from _access(m, _status(st.W_MAGIC), 0)  # read-only
        out["magic2"], _ = yield from _access(m, _status(st.W_MAGIC))
        out["spare"], _ = yield from _access(m, _status(15))

    out = _run(script)
    assert out["magic"] == 0x4D524745
    assert out["version"] == 3
    assert out["link"] == 0x10E
    assert out["ident"] == 0b101
    assert out["records"] == 77
    assert out["seq"] == 0x12345678
    assert out["magic2"] == 0x4D524745
    assert out["spare"] == 0


def test_user_region_write_read_through_cdc():
    def script(dut, out):
        m = dut.master
        for i in range(8):
            yield from _access(m, USER_BASE + 4 * i, 0x1000 + i)
        out["vals"] = []
        for i in range(8):
            v, _ = yield from _access(m, USER_BASE + 4 * i)
            out["vals"].append(v)
        out["timeouts"], _ = yield from _access(m, _status(st.W_USER_TIMEOUTS))

    out = _run(script)
    assert out["vals"] == [0x1000 + i for i in range(8)]
    assert out["timeouts"] == 0


def test_unmapped_addresses_answer_ffffffff_and_count():
    def script(dut, out):
        m = dut.master
        out["a"], out["na"] = yield from _access(m, 0x00000000)
        out["b"], _ = yield from _access(m, USER_BASE + 0x800)  # past the region
        out["c"], _ = yield from _access(m, STATUS_BASE + 0x40)
        yield from _access(m, 0xB0000000, 1)
        out["errors"], _ = yield from _access(m, _status(st.W_BUS_ERRORS))

    out = _run(script)
    assert out["a"] == out["b"] == out["c"] == 0xFFFFFFFF
    assert out["na"] <= 3
    assert out["errors"] == 4


def test_user_design_that_never_acks():
    def script(dut, out):
        m = dut.master
        yield from _access(m, USER_BASE + 4, 0xAAAA)
        yield dut.hang.eq(1)
        out["hung"], out["n_hung"] = yield from _access(m, USER_BASE + 4)
        out["stalled"], _ = yield from _access(m, _status(st.W_USER_STALLED))
        # While stuck, further user accesses are refused at once.
        out["refused"], out["n_refused"] = yield from _access(m, USER_BASE + 8)
        out["timeouts"], _ = yield from _access(m, _status(st.W_USER_TIMEOUTS))
        # The status block stays readable throughout.
        out["magic"], _ = yield from _access(m, _status(st.W_MAGIC))
        # The design recovers: the stale access completes, the region works.
        yield dut.hang.eq(0)
        for _ in range(40):
            yield
        out["stalled2"], _ = yield from _access(m, _status(st.W_USER_STALLED))
        out["after"], _ = yield from _access(m, USER_BASE + 4)
        yield from _access(m, USER_BASE + 8, 0xBBBB)
        out["after8"], _ = yield from _access(m, USER_BASE + 8)

    out = _run(script)
    assert out["hung"] == 0xFFFFFFFF
    assert TIMEOUT <= out["n_hung"] <= TIMEOUT + 5
    assert out["stalled"] == 1
    assert out["refused"] == 0xFFFFFFFF and out["n_refused"] <= 3
    assert out["timeouts"] == 2
    assert out["magic"] == 0x4D524745
    assert out["stalled2"] == 0
    # The late ack of the abandoned read is not mistaken for a new answer.
    assert out["after"] == 0xAAAA
    assert out["after8"] == 0xBBBB


def test_uptime_counts_milliseconds():
    def script(dut, out):
        m = dut.master
        a, _ = yield from _access(m, _status(st.W_UPTIME_MS))
        for _ in range(3000):  # clk_freq 1 MHz in this harness: 3 ms
            yield
        b, _ = yield from _access(m, _status(st.W_UPTIME_MS))
        out["delta"] = b - a

    out = _run(script)
    assert out["delta"] in (3, 4)
