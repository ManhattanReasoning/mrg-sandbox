"""User SPI flash: the pin map, the command allowlist, the port contract and
its path through export, and the SoC wiring.

The contract checks need nothing; the export round trips need yosys (and
amaranth for the Amaranth one); the SoC tests need LiteX. Each self-skips
without what it needs. The guard itself is simulated in test_flashguard.py.
"""

import shutil
import textwrap

import pytest

from cloud_fpga_firmware.gpio import GPIO_PINS
from cloud_fpga_firmware.spiflash import (
    ALLOWED_COMMANDS,
    FLASH_BALLS,
    FLASH_PINS,
    NO_SPIFLASH,
    NOTABLE_REFUSED,
    SPIFLASH_PORTS,
    SpiflashContractError,
    SpiflashSpec,
    read_spiflash_spec,
    spiflash_spec,
)

needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="yosys not installed"
)

FULL = {
    "spiflash_cs_n": (1, "output"),
    "spiflash_sck": (1, "output"),
    "spiflash_dq_o": (4, "output"),
    "spiflash_dq_oe": (4, "output"),
    "spiflash_dq_i": (4, "input"),
}


class TestPinsAndCommands:
    def test_flash_balls(self):
        # Lattice FPGA-EB-02017-1.3 and the hardware probe of 2026-12.
        assert FLASH_PINS == {
            "cs_n": "R2", "dq0": "W2", "dq1": "V2", "dq2": "Y2", "dq3": "W1",
        }  # fmt: skip

    def test_no_overlap_with_gpio_or_platform(self):
        assert not FLASH_BALLS & {p.ball for p in GPIO_PINS}
        pytest.importorskip("litex")
        from cloud_fpga_firmware.platform import _io

        used = set()
        for res in _io:
            for item in res[2:]:
                for c in getattr(item, "constraints", [item]):
                    used.update(getattr(c, "identifiers", []))
        assert used and not FLASH_BALLS & used

    def test_no_write_command_is_allowed(self):
        # Every write, erase, status/config write, OTP and lock command of
        # the MX25L12835F family, and anything changing the bus mode.
        writes = {
            0x06, 0x04, 0x02, 0x38, 0x20, 0x52, 0xD8, 0x60, 0xC7, 0x01,
            0x35, 0x38, 0xF5, 0x2F, 0xB1, 0xC1, 0xB9, 0xB0, 0x30, 0x7A,
            0x75, 0x68, 0x98, 0x7E, 0x36, 0x39, 0x29, 0x2B, 0xC0,
        }  # fmt: skip
        assert not writes & set(ALLOWED_COMMANDS)
        assert not set(NOTABLE_REFUSED) & set(ALLOWED_COMMANDS)

    def test_allowlist_is_the_documented_one(self):
        assert set(ALLOWED_COMMANDS) == {
            0x03, 0x0B, 0x3B, 0x6B, 0xBB, 0xEB, 0x9F, 0x05, 0x5A, 0xAB, 0x66, 0x99,
        }  # fmt: skip


class TestSpec:
    def test_no_ports(self):
        assert spiflash_spec({}) == NO_SPIFLASH and not NO_SPIFLASH.enabled

    def test_full(self):
        assert spiflash_spec(FULL) == SpiflashSpec(enabled=True, has_blocked=False)

    def test_with_blocked(self):
        ports = dict(FULL, spiflash_blocked=(1, "input"))
        assert spiflash_spec(ports) == SpiflashSpec(enabled=True, has_blocked=True)

    @pytest.mark.parametrize(
        "change, match",
        [
            ({"spiflash_dq_o": (1, "output")}, "4-bit output"),
            ({"spiflash_dq_oe": (4, "input")}, "never drives"),
            ({"spiflash_dq_i": (4, "output")}, "4-bit input"),
            ({"spiflash_clk": (1, "output")}, "unknown spiflash port"),
            ({"spiflash_wp_n": (1, "output")}, "unknown spiflash port"),
        ],
    )
    def test_bad_ports(self, change, match):
        with pytest.raises(SpiflashContractError, match=match):
            spiflash_spec(dict(FULL, **change))

    @pytest.mark.parametrize("missing", sorted(FULL))
    def test_partial_set(self, missing):
        ports = {k: v for k, v in FULL.items() if k != missing}
        with pytest.raises(SpiflashContractError, match="missing spiflash port"):
            spiflash_spec(ports)

    def test_contract_table_matches(self):
        assert {k: v for k, v in SPIFLASH_PORTS.items() if k in FULL} == FULL


_WB = """
    input  wire clk, input wire rst,
    input  wire wb_cyc, input wire wb_stb, input wire wb_we,
    input  wire [8:0] wb_adr, input wire [31:0] wb_dat_w,
    input  wire [3:0] wb_sel,
    output reg [31:0] wb_dat_r, output reg wb_ack"""

_FLASH_PORTS = """,
    output wire spiflash_cs_n, output wire spiflash_sck,
    output wire [3:0] spiflash_dq_o, output wire [3:0] spiflash_dq_oe,
    input  wire [3:0] spiflash_dq_i"""

_FLASH_BODY = """
    assign spiflash_cs_n = 1'b1;
    assign spiflash_sck = 1'b0;
    assign spiflash_dq_o = 4'b0000;
    assign spiflash_dq_oe = 4'b0001;"""


def _verilog(tmp_path, ports, body=""):
    path = tmp_path / "design.v"
    path.write_text(
        textwrap.dedent(
            f"""
            module top({_WB}{ports});
                always @(posedge clk) begin
                    wb_ack <= wb_cyc && wb_stb;
                    wb_dat_r <= 32'b0;
                end
            {body}
            endmodule
            """
        )
    )
    return path


@needs_yosys
class TestVerilogExport:
    def test_ports_reach_user_design(self, tmp_path):
        from cloud_fpga_firmware.export import export_verilog_design

        path = _verilog(tmp_path, _FLASH_PORTS, _FLASH_BODY)
        out = export_verilog_design(str(path), str(tmp_path / "o"))
        assert read_spiflash_spec(out) == SpiflashSpec(enabled=True)

    def test_with_blocked_and_gpio(self, tmp_path):
        from cloud_fpga_firmware.export import export_verilog_design
        from cloud_fpga_firmware.gpio import read_gpio_spec

        path = _verilog(
            tmp_path,
            _FLASH_PORTS
            + ",\n    input wire spiflash_blocked, input wire [1:0] gpio_i",
            _FLASH_BODY,
        )
        out = export_verilog_design(str(path), str(tmp_path / "o"))
        assert read_spiflash_spec(out) == SpiflashSpec(enabled=True, has_blocked=True)
        assert read_gpio_spec(out).width == 2

    def test_without_flash_still_works(self, tmp_path):
        from cloud_fpga_firmware.export import export_verilog_design

        out = export_verilog_design(str(_verilog(tmp_path, "")), str(tmp_path / "o"))
        assert read_spiflash_spec(out) == NO_SPIFLASH

    def test_partial_ports_rejected(self, tmp_path):
        from cloud_fpga_firmware.export import resolve_verilog_top

        path = _verilog(
            tmp_path,
            ",\n    output wire spiflash_cs_n, output wire spiflash_sck",
            "assign spiflash_cs_n = 1; assign spiflash_sck = 0;",
        )
        with pytest.raises(SystemExit, match="missing spiflash port"):
            resolve_verilog_top(str(path))

    def test_unknown_flash_port_rejected(self, tmp_path):
        from cloud_fpga_firmware.export import resolve_verilog_top

        path = _verilog(
            tmp_path,
            _FLASH_PORTS + ",\n    output wire spiflash_wp_n",
            _FLASH_BODY + "\n    assign spiflash_wp_n = 0;",
        )
        with pytest.raises(SystemExit, match="got none"):
            resolve_verilog_top(str(path))


_AMARANTH = """
from amaranth.hdl import Elaboratable, Module, Signal

class Design(Elaboratable):
    def __init__(self):
        self.wb_cyc = Signal()
        self.wb_stb = Signal()
        self.wb_we = Signal()
        self.wb_adr = Signal(9)
        self.wb_dat_w = Signal(32)
        self.wb_sel = Signal(4)
        self.wb_dat_r = Signal(32)
        self.wb_ack = Signal()
        self.spiflash_cs_n = Signal(init=1)
        self.spiflash_sck = Signal()
        self.spiflash_dq_o = Signal(4)
        self.spiflash_dq_oe = Signal(4)
        self.spiflash_dq_i = Signal(4)

    def elaborate(self, platform):
        m = Module()
        m.d.sync += self.wb_ack.eq(self.wb_cyc & self.wb_stb & ~self.wb_ack)
        m.d.sync += self.wb_dat_r.eq(self.spiflash_dq_i)
        m.d.sync += self.spiflash_cs_n.eq(~self.wb_dat_w[0])
        m.d.sync += self.spiflash_sck.eq(self.wb_dat_w[1])
        m.d.comb += self.spiflash_dq_o.eq(self.wb_dat_w[4:8])
        {drive_oe}
        return m
"""


@needs_yosys
class TestAmaranthExport:
    def _export(self, tmp_path, drive_oe):
        pytest.importorskip("amaranth")
        from cloud_fpga_firmware.export import export_user_design

        path = tmp_path / "design.py"
        path.write_text(_AMARANTH.format(drive_oe=drive_oe))
        return export_user_design(str(path), str(tmp_path / "o"))

    def test_ports(self, tmp_path):
        out = self._export(tmp_path, "m.d.comb += self.spiflash_dq_oe.eq(0b0001)")
        assert read_spiflash_spec(out) == SpiflashSpec(enabled=True)

    def test_undriven_output_is_rejected(self, tmp_path):
        with pytest.raises(SystemExit, match="never drives"):
            self._export(tmp_path, "pass")


def test_platform_resource():
    pytest.importorskip("litex")
    from cloud_fpga_firmware.platform import ECP5EvalPlatform, spiflash_io

    (res,) = spiflash_io()
    platform = ECP5EvalPlatform()
    platform.add_extension([res])
    pads = platform.request("user_spiflash")
    assert len(pads.cs_n) == 1 and len(pads.dq) == 4
    subs = {s.name: s.constraints[0].identifiers for s in res[2:4]}
    assert subs == {"cs_n": ["R2"], "dq": ["W2", "V2", "Y2", "W1"]}


def test_soc_instantiates_guard_and_usrmclk():
    """The SoC wires the flash only through the guard, with one USRMCLK."""
    pytest.importorskip("litex")
    from migen.fhdl.specials import Instance

    from cloud_fpga_firmware.platform import ECP5EvalPlatform
    from cloud_fpga_firmware.soc import CloudFPGASoC

    def build(spec):
        platform = ECP5EvalPlatform()
        soc = CloudFPGASoC(platform, spiflash=spec)
        usr = [
            s
            for s in soc._fragment.specials
            if isinstance(s, Instance) and s.of == "USRMCLK"
        ]
        return soc, usr

    soc, usr = build(SpiflashSpec(enabled=True, has_blocked=True))
    assert len(usr) == 1
    assert hasattr(soc.user, "flashguard")
    inst = next(
        s
        for s in soc.user._fragment.specials
        if isinstance(s, Instance) and s.of == "user_design"
    )
    names = {item.name for item in inst.items}
    assert set(SPIFLASH_PORTS) <= names

    soc, usr = build(NO_SPIFLASH)
    assert usr == [] and not hasattr(soc.user, "flashguard")


@pytest.mark.parametrize(
    "spec",
    [
        SpiflashSpec(enabled=True, has_blocked=True),
        SpiflashSpec(reader=True),
        NO_SPIFLASH,
    ],
    ids=["pins", "reader", "none"],
)
def test_etherbone_soc_wires_the_flash_like_the_cpu_soc(spec):
    """MRG_PLATFORM=etherbone reaches the flash the same way: only through
    the guard (and the read engine), with one USRMCLK, and only when asked."""
    pytest.importorskip("litex")
    pytest.importorskip("liteeth")
    from migen.fhdl.specials import Instance

    from cloud_fpga_firmware.eb_soc import CloudFPGAEtherboneSoC
    from cloud_fpga_firmware.platform import ECP5EvalPlatform

    soc = CloudFPGAEtherboneSoC(ECP5EvalPlatform(), spiflash=spec)
    frag = soc.get_fragment()
    usr = [s for s in frag.specials if isinstance(s, Instance) and s.of == "USRMCLK"]
    assert len(usr) == (1 if spec.uses_flash else 0)
    assert hasattr(soc.user, "flashguard") == spec.uses_flash
    assert hasattr(soc.user, "flashreader") == spec.reader
