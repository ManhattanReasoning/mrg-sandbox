"""Simulation tests for SpiFlashGuard, the read-only filter in front of the flash.

A Python model of the flash watches the guard's pad side every cycle and
records what a real flash would latch: the rising SCK edges of each
transaction and the DQ lines at those edges. Every test checks the safety
properties on that record (``_check_safe``), whatever the design did:

* during the first eight edges of a transaction DQ0 is driven and was stable
  since the cycle before the edge, and DQ1..DQ3 (SO, WP#, HOLD#) are driven
  high, so the flash sees one plain SPI command byte;
* that byte is an allowed command whenever the flash saw all eight bits;
* SCK never changes in the same cycle as CS.

Then: legitimate reads return the model's data, every refused command is
cut short and flags spiflash_blocked, and random and adversarial stimulus
never gets a refused byte through.

Requires migen; skipped where it is not installed.
"""

import random

import pytest

pytest.importorskip("migen")

from migen.sim import passive, run_simulation  # noqa: E402

from cloud_fpga_firmware.flashguard import SpiFlashGuard  # noqa: E402
from cloud_fpga_firmware.spiflash import (  # noqa: E402
    ALLOWED_COMMANDS,
    NOTABLE_REFUSED,
)

JEDEC_ID = bytes([0xC2, 0x20, 0x18])
MEM = bytes((i * 7 + 3) & 0xFF for i in range(256))


class FlashModel:
    """What a flash on the pads would see, plus answers to 0x03 and 0x9F."""

    def __init__(self, dut):
        self.dut = dut
        self.transactions = []  # one list of edge records per CS-low period
        self.violations = []

    @passive
    def run(self):
        dut = self.dut
        prev = None
        edges = None
        out_bits = []
        cycle = 0
        while True:
            cs = yield dut.pad_cs_n
            sck = yield dut.pad_sck
            o = yield dut.pad_dq_o
            oe = yield dut.pad_dq_oe
            if prev is not None:
                p_cs, p_sck, p_o, p_oe = prev
                if cs != p_cs and sck != p_sck:
                    self.violations.append(f"cycle {cycle}: SCK changed with CS")
                if not cs and p_cs:
                    edges, out_bits = [], []
                    self.transactions.append(edges)
                if not cs and not p_cs and sck and not p_sck:
                    edges.append(
                        {
                            "dq0": o & 1,
                            "oe": oe,
                            "o": o,
                            "dq0_stable": (o ^ p_o) & 1 == 0 and (oe ^ p_oe) & 1 == 0,
                        }
                    )
                    out_bits = self._answer(edges) or out_bits
                if not cs and not p_cs and p_sck and not sck and out_bits:
                    # Shift out on the falling edge, on SO (DQ1).
                    yield dut.pad_dq_i.eq(out_bits.pop(0) << 1)
            prev = (cs, sck, o, oe)
            cycle += 1
            yield

    @staticmethod
    def _byte(bits):
        v = 0
        for b in bits:
            v = (v << 1) | b
        return v

    def _answer(self, edges):
        """Bits to shift out once the edges so far complete a request."""
        bits = [e["dq0"] for e in edges]
        if len(bits) == 8 and self._byte(bits) == 0x9F:
            data = JEDEC_ID
        elif len(bits) == 32 and self._byte(bits[:8]) == 0x03:
            addr = self._byte(bits[8:32])
            data = MEM[addr & 0xFF :] + MEM
        else:
            return []
        return [(byte >> (7 - i)) & 1 for byte in data[:64] for i in range(8)]

    def commands(self):
        """The command byte of every transaction that got all eight bits."""
        return [
            self._byte([e["dq0"] for e in t[:8]])
            for t in self.transactions
            if len(t) >= 8
        ]


def _check_safe(model):
    assert not model.violations, model.violations[:5]
    for t in model.transactions:
        for n, e in enumerate(t[:8]):
            assert e["oe"] == 0b1111, f"edge {n}: DQ lines not all driven ({e})"
            assert e["o"] >> 1 == 0b111, f"edge {n}: SO/WP#/HOLD# not high ({e})"
            assert e["dq0_stable"], f"edge {n}: DQ0 changed with the edge"
    for cmd in model.commands():
        assert cmd in ALLOWED_COMMANDS, f"refused command 0x{cmd:02X} reached the flash"


def _run(body, *, check=True):
    dut = SpiFlashGuard()
    model = FlashModel(dut)
    result = {}

    def gen():
        result.update((yield from body(dut)) or {})

    run_simulation(dut, [gen(), model.run()])
    if check:
        _check_safe(model)
    return dut, model, result


HALF = 3  # cycles per SCK half period in the bit-banged driver
# Cycles from the driver writing sck = 0 to the new bit in dq_i: the write
# lands at the next edge (1), the guard registers the pad (2), the model
# answers a cycle later, like a flash with a full cycle of clock-to-output
# delay (3), the guard registers dq_i (4).
READ_DELAY = 4


def _xfer(dut, out_bytes, n_read=0, *, release=True, out=None):
    """Bit-bang one SPI mode 0 transaction from the design side.

    Drives DQ0 while SCK is low, raises SCK, reads SO (dq_i[1]) READ_DELAY
    cycles after each falling edge. Returns the bytes read.
    """
    yield dut.dq_oe.eq(0b0001)
    yield dut.cs_n.eq(0)
    for _ in range(HALF):
        yield
    for byte in out_bytes:
        for i in range(8):
            yield dut.dq_o.eq((byte >> (7 - i)) & 1)
            yield
            yield dut.sck.eq(1)
            for _ in range(HALF):
                yield
            yield dut.sck.eq(0)
            for _ in range(HALF):
                yield
    data = []
    for _ in range(n_read):
        v = 0
        for _ in range(8):
            # The falling edge before this bit was driven above / below.
            for _ in range(READ_DELAY - HALF):
                yield
            v = (v << 1) | (((yield dut.dq_i) >> 1) & 1)
            yield dut.sck.eq(1)
            for _ in range(HALF):
                yield
            yield dut.sck.eq(0)
            for _ in range(HALF):
                yield
        data.append(v)
    if release:
        yield dut.cs_n.eq(1)
        for _ in range(HALF + 2):
            yield
    if out is not None:
        out.extend(data)
    return data


def test_read_jedec_id():
    got = []

    def body(dut):
        yield from _xfer(dut, [0x9F], 3, out=got)

    _, model, _ = _run(body)
    assert bytes(got) == JEDEC_ID
    assert model.commands() == [0x9F]


def test_read_data():
    got = []

    def body(dut):
        yield from _xfer(dut, [0x03, 0x00, 0x00, 0x10], 8, out=got)

    _run(body)
    assert bytes(got) == MEM[0x10:0x18]


@pytest.mark.parametrize("cmd", sorted(NOTABLE_REFUSED))
def test_refused_command_is_cut_short(cmd):
    seen = {}

    def body(dut):
        yield from _xfer(dut, [cmd, 0x00, 0x00, 0x00], release=False)
        seen["blocked"] = yield dut.blocked
        seen["pad_cs_n"] = yield dut.pad_cs_n
        yield dut.cs_n.eq(1)
        for _ in range(3):
            yield
        seen["blocked_after"] = yield dut.blocked
        # The next transaction works normally.
        yield from _xfer(dut, [0x9F], 1)

    _, model, _ = _run(body)
    assert seen == {"blocked": 1, "pad_cs_n": 1, "blocked_after": 0}
    first, second = model.transactions
    assert len(first) == 7, "the flash must see 7 bits of a refused command, no more"
    assert model.commands() == [0x9F]


def test_every_byte_value():
    """All 256 command bytes: allowed ones pass, the rest never complete."""

    def body(dut):
        for cmd in range(256):
            yield from _xfer(dut, [cmd])

    _, model, _ = _run(body)
    assert len(model.transactions) == 256
    passed = [len(t) == 8 for t in model.transactions]
    assert [c for c in range(256) if passed[c]] == sorted(ALLOWED_COMMANDS)


def test_hold_and_wp_cannot_be_pulled_low_during_the_command():
    """HOLD# low would make the flash skip edges the guard counted."""

    def body(dut):
        yield dut.dq_oe.eq(0b1001)
        yield dut.cs_n.eq(0)
        yield
        for i, bit in enumerate([0, 0, 0, 0, 0, 1, 1, 0]):  # 0x06 = WREN
            yield dut.dq_o.eq(bit | (0 if i % 2 else 0b1100))
            yield
            yield dut.sck.eq(1)
            yield
            yield dut.sck.eq(0)
            yield
        yield dut.cs_n.eq(1)
        yield
        yield

    _, model, _ = _run(body)
    assert len(model.transactions[0]) == 7


def test_data_changed_with_the_clock_is_held():
    """DQ0 changing in the same cycle as SCK rises: the guard records the
    value that was on the pad, and the flash latches that value too."""

    def body(dut):
        yield dut.dq_oe.eq(0b0001)
        yield dut.cs_n.eq(0)
        yield
        yield
        # Each cycle: present a bit of 0x03 and, in the edge cycle, switch
        # DQ0 to a bit of 0x06 (WREN).
        for good, bad in zip([0, 0, 0, 0, 0, 0, 1, 1], [0, 0, 0, 0, 0, 1, 1, 0]):
            yield dut.dq_o.eq(good)
            yield
            yield dut.sck.eq(1)
            yield dut.dq_o.eq(bad)
            yield
            yield dut.sck.eq(0)
            yield
        yield dut.cs_n.eq(1)
        yield
        yield

    _, model, _ = _run(body)
    (t,) = model.transactions
    assert len(t) == 8 and model.commands() == [0x03]


def test_floating_dq0_is_driven_anyway():
    def body(dut):
        yield dut.dq_oe.eq(0)
        yield dut.cs_n.eq(0)
        yield
        for _ in range(8):
            yield dut.sck.eq(1)
            yield
            yield dut.sck.eq(0)
            yield
        yield dut.cs_n.eq(1)
        yield
        yield

    _, model, _ = _run(body)
    # 0x00 is not allowed: refused at the eighth edge, never floating.
    assert len(model.transactions[0]) == 7


def test_sck_toggling_with_cs():
    """CS and SCK switched together every cycle: no edge is ambiguous."""

    def body(dut):
        for i in range(400):
            yield dut.cs_n.eq((i >> 1) & 1)
            yield dut.sck.eq(i & 1)
            yield dut.dq_o.eq(0b0001 if i % 3 else 0)
            yield

    _run(body)


@pytest.mark.parametrize("seed", range(6))
def test_random_stimulus_is_safe(seed):
    rng = random.Random(seed)

    def body(dut):
        cs = 1
        for _ in range(20000):
            if rng.random() < 0.02:
                cs ^= 1
            yield dut.cs_n.eq(cs)
            yield dut.sck.eq(rng.getrandbits(1))
            yield dut.dq_o.eq(rng.getrandbits(4))
            yield dut.dq_oe.eq(rng.getrandbits(4))
            yield

    _, model, _ = _run(body)
    assert len(model.transactions) > 100


@pytest.mark.parametrize("seed", range(4))
def test_random_commands_well_formed(seed):
    """Well-formed transactions with random command bytes and random
    lengths: only allowed bytes complete."""
    rng = random.Random(100 + seed)

    def body(dut):
        for _ in range(60):
            n = rng.randrange(1, 4)
            yield from _xfer(dut, [rng.getrandbits(8) for _ in range(n)])

    _, model, _ = _run(body)
    assert all(c in ALLOWED_COMMANDS for c in model.commands())
