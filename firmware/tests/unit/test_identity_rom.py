"""Simulation tests for the Etherbone platform's identity ROM boot loader
(identity_rom.py): a patched image opens the network with the right MAC and
IP; the placeholder, a bad check word, a wrong magic or version, or a MAC with
high bits set keep it shut (the CPU firmware's identity_load() rules).
"""

import pytest

pytest.importorskip("migen")

from migen import Module  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from cloud_fpga_firmware.identity import (  # noqa: E402
    _check_word,
    identity_words,
    load_placeholder,
    parse_identity,
)
from cloud_fpga_firmware.identity_rom import IdentityROM  # noqa: E402


class _DUT(Module):
    def __init__(self, words):
        self.submodules.rom = IdentityROM(words)


def _boot(words, cycles=20):
    dut = _DUT(words)
    out = {}

    def run():
        trace = []
        for _ in range(cycles):
            trace.append(
                ((yield dut.rom.ok), (yield dut.rom.bad), (yield dut.rom.done))
            )
            yield
        out["trace"] = trace
        for name in ("ok", "bad", "done", "mac_address", "ip_address", "board_id"):
            out[name] = yield getattr(dut.rom, name)

    run_simulation(dut, run())
    return out


def _wb_read(bus, adr):
    yield bus.adr.eq(adr)
    yield bus.cyc.eq(1)
    yield bus.stb.eq(1)
    yield
    while not (yield bus.ack):
        yield
    value = yield bus.dat_r
    yield bus.cyc.eq(0)
    yield bus.stb.eq(0)
    yield
    return value


@pytest.mark.parametrize("board_id", [0, 2, 7, 153])
def test_valid_identity_sets_mac_and_ip(board_id):
    words = identity_words(board_id)
    ident = parse_identity(words)
    out = _boot(words)
    assert (out["ok"], out["bad"], out["done"]) == (1, 0, 1)
    assert out["mac_address"] == int.from_bytes(bytes(ident.mac), "big")
    assert out["ip_address"] == int.from_bytes(bytes(ident.ip), "big")
    assert out["board_id"] == board_id
    # Decided within a dozen cycles of reset.
    assert [t[2] for t in out["trace"]].index(1) <= 12


def test_placeholder_is_rejected():
    out = _boot(load_placeholder())
    assert (out["ok"], out["bad"], out["done"]) == (0, 1, 1)
    assert out["mac_address"] == 0 and out["ip_address"] == 0


def _tampered(index, value):
    words = identity_words(2)
    words[index] = value
    return words


@pytest.mark.parametrize(
    "words",
    [
        pytest.param(_tampered(6, identity_words(2)[6] ^ 1), id="bad-check-word"),
        pytest.param(_tampered(0, 0x4D524748), id="bad-magic"),
        pytest.param(_tampered(1, 2), id="bad-version"),
    ],
)
def test_bad_identity_is_rejected(words):
    out = _boot(words)
    assert (out["ok"], out["bad"]) == (0, 1)


def test_mac_high_bits_rejected_even_with_matching_check():
    words = identity_words(2)
    words[4] |= 0x00010000
    words[6] = _check_word(words)  # consistent check word, still invalid
    out = _boot(words)
    assert (out["ok"], out["bad"]) == (0, 1)


def test_ok_never_glitches_on_a_bad_image():
    out = _boot(load_placeholder(), cycles=40)
    assert all(ok == 0 for ok, _, _ in out["trace"])


def test_bus_reads_back_the_image_after_boot():
    words = identity_words(5)
    dut = _DUT(words)
    got = []

    def run():
        for adr in (0, 1, 2, 3, 4, 5, 6, 7, 300, 511):
            got.append((yield from _wb_read(dut.rom.bus, adr)))

    run_simulation(dut, run())
    assert got == [words[a] for a in (0, 1, 2, 3, 4, 5, 6, 7, 300, 511)]


def test_bus_writes_are_ignored():
    words = identity_words(5)
    dut = _DUT(words)
    got = {}

    def run():
        bus = dut.rom.bus
        for _ in range(12):
            yield
        yield bus.adr.eq(3)
        yield bus.dat_w.eq(0xDEADBEEF)
        yield bus.we.eq(1)
        yield bus.cyc.eq(1)
        yield bus.stb.eq(1)
        yield
        while not (yield bus.ack):
            yield
        yield bus.we.eq(0)
        yield bus.cyc.eq(0)
        yield bus.stb.eq(0)
        yield
        got["w3"] = yield from _wb_read(bus, 3)
        got["ip"] = yield dut.rom.ip_address

    run_simulation(dut, run())
    assert got["w3"] == words[3]
    assert got["ip"] == words[3]
