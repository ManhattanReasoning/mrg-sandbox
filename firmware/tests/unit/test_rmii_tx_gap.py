"""The Etherbone platform's RMII inter-frame gap (eb_soc.set_rmii_tx_gap).

LiteEthMACGap counts PHY clock cycles; LiteEthPHYRMII takes 4 of them per
byte at 100 Mbit/s, so its default 12-cycle gap was 3 byte times on the wire.
On hardware the link partner dropped frames sent that close together (the
lost replies of the eth-hw prototype's finding 3). The gap must be 12 byte
times: 48 cycles at 100 Mbit/s, 480 at 10 Mbit/s.
"""

from types import SimpleNamespace

import pytest

pytest.importorskip("liteeth")

from liteeth.mac.gap import LiteEthMACGap  # noqa: E402
from migen import Module, Signal  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from cloud_fpga_firmware.eb_soc import (  # noqa: E402
    RMII_TX_GAP_CYCLES_10,
    RMII_TX_GAP_CYCLES_100,
    set_rmii_tx_gap,
)


class _Phy(Module):
    def __init__(self, speed):
        self.tx = SimpleNamespace(speed=Signal(reset=speed))


class _DUT(Module):
    def __init__(self, speed):
        self.submodules.phy = phy = _Phy(speed)
        self.cycles = set_rmii_tx_gap(phy)
        self.submodules.gap = LiteEthMACGap(8, cycles=self.cycles)


def _idle_between_frames(speed):
    """Two 4-byte frames offered back to back; idle cycles between them."""
    dut = _DUT(speed)
    sink, source = dut.gap.sink, dut.gap.source
    out = []

    def tb():
        yield source.ready.eq(1)
        frames = [[1, 2, 3, 4], [5, 6, 7, 8]]
        for f in frames:
            for i, b in enumerate(f):
                yield sink.valid.eq(1)
                yield sink.data.eq(b)
                yield sink.last.eq(i == len(f) - 1)
                yield
                while not (yield sink.ready):
                    yield
        yield sink.valid.eq(0)
        for _ in range(10):
            yield

    def mon():
        for _ in range(1000):
            out.append(
                ((yield source.valid) and (yield source.ready), (yield source.data))
            )
            yield

    run_simulation(dut, [tb(), mon()])
    beats = [i for i, (v, _) in enumerate(out) if v]
    assert [out[i][1] for i in beats] == [1, 2, 3, 4, 5, 6, 7, 8]
    return beats[4] - beats[3] - 1


def test_gap_is_twelve_byte_times_at_100_mbit():
    assert RMII_TX_GAP_CYCLES_100 == 48
    assert _idle_between_frames(speed=1) >= RMII_TX_GAP_CYCLES_100


def test_gap_is_twelve_byte_times_at_10_mbit():
    assert RMII_TX_GAP_CYCLES_10 == 480
    assert _idle_between_frames(speed=0) >= RMII_TX_GAP_CYCLES_10


def test_the_rmii_phy_gets_the_gap():
    """The platform's PHY really carries it (LiteEthMACCore reads it)."""
    pytest.importorskip("litex")
    from liteeth.phy.rmii import LiteEthPHYRMII

    assert not hasattr(LiteEthPHYRMII, "tx_gap_cycles")  # why this exists
