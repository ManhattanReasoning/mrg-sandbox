"""The read engine's port contract (spiflash_rd_*), its path through export,
and its SoC wiring. The engine itself: test_flashreader.py (simulation) and
test_flashreader_formal.py (proof); the example design:
test_spiflash_quad_example.py.
"""

import shutil
import textwrap

import pytest

from cloud_fpga_firmware.flashreader import READER_COMMANDS
from cloud_fpga_firmware.spiflash import (
    ALLOWED_COMMANDS,
    READER_PORTS,
    READER_REQUIRED,
    SpiflashContractError,
    SpiflashSpec,
    read_spiflash_spec,
    spiflash_spec,
)

needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="yosys not installed"
)

READER = {k: v for k, v in READER_PORTS.items() if k in READER_REQUIRED}


def test_reader_commands_are_reads_the_guard_allows():
    assert READER_COMMANDS <= set(ALLOWED_COMMANDS)
    assert READER_COMMANDS == {0x66, 0x05, 0x03, 0x6B}


class TestSpec:
    def test_required_only(self):
        assert spiflash_spec(READER) == SpiflashSpec(reader=True)
        assert spiflash_spec(READER).uses_flash

    def test_with_mode_and_status(self):
        ports = dict(
            READER, spiflash_rd_mode=(2, "input"), spiflash_rd_status=(8, "input")
        )
        assert spiflash_spec(ports) == SpiflashSpec(
            reader=True, has_mode=True, has_status=True
        )

    @pytest.mark.parametrize("missing", sorted(READER))
    def test_partial_set(self, missing):
        ports = {k: v for k, v in READER.items() if k != missing}
        with pytest.raises(SpiflashContractError, match="missing spiflash port"):
            spiflash_spec(ports)

    def test_not_both_kinds(self):
        ports = dict(READER, spiflash_cs_n=(1, "output"))
        with pytest.raises(SpiflashContractError, match="not both"):
            spiflash_spec(ports)

    @pytest.mark.parametrize(
        "change, match",
        [
            ({"spiflash_rd_addr": (32, "output")}, "24-bit output"),
            ({"spiflash_rd_ack": (1, "input")}, "never drives"),
            ({"spiflash_rd_mode": (2, "output")}, "2-bit input"),
            ({"spiflash_rd_cmd": (8, "output")}, "unknown spiflash port"),
        ],
    )
    def test_bad_ports(self, change, match):
        with pytest.raises(SpiflashContractError, match=match):
            spiflash_spec(dict(READER, **change))


_DESIGN = """
module top (
    input  wire clk, input wire rst,
    input  wire wb_cyc, input wire wb_stb, input wire wb_we,
    input  wire [8:0] wb_adr, input wire [31:0] wb_dat_w,
    input  wire [3:0] wb_sel,
    output reg [31:0] wb_dat_r, output reg wb_ack,
    output wire spiflash_rd_start, output wire [23:0] spiflash_rd_addr,
    output wire [23:0] spiflash_rd_len, input wire spiflash_rd_ready,
    input  wire [7:0] spiflash_rd_data, input wire spiflash_rd_valid,
    output wire spiflash_rd_ack{extra}
);
    always @(posedge clk) begin
        wb_ack <= wb_cyc && wb_stb && !wb_ack;
        wb_dat_r <= {{spiflash_rd_ready, spiflash_rd_valid, spiflash_rd_data}};
    end
    assign spiflash_rd_start = wb_cyc && wb_we;
    assign spiflash_rd_addr = wb_dat_w[23:0];
    assign spiflash_rd_len = 24'd16;
    assign spiflash_rd_ack = 1'b1;
endmodule
"""


@needs_yosys
class TestVerilogExport:
    def _export(self, tmp_path, extra=""):
        from cloud_fpga_firmware.export import export_verilog_design

        path = tmp_path / "design.v"
        path.write_text(textwrap.dedent(_DESIGN.format(extra=extra)))
        return export_verilog_design(str(path), str(tmp_path / "o"))

    def test_required_ports(self, tmp_path):
        assert read_spiflash_spec(self._export(tmp_path)) == SpiflashSpec(reader=True)

    def test_with_mode(self, tmp_path):
        out = self._export(tmp_path, ",\n    input wire [1:0] spiflash_rd_mode")
        assert read_spiflash_spec(out) == SpiflashSpec(reader=True, has_mode=True)

    def test_mixed_is_refused(self, tmp_path):
        with pytest.raises(SystemExit, match="not both"):
            self._export(tmp_path, ",\n    output wire spiflash_cs_n")


def test_soc_wires_reader_guard_and_one_usrmclk():
    """The reader and its guard are in cd_sys, the design's ports in cd_user,
    and the pads are reached only through the guard."""
    pytest.importorskip("litex")
    from migen.fhdl.specials import Instance

    from cloud_fpga_firmware.flashguard import SpiFlashGuard
    from cloud_fpga_firmware.flashreader import SpiFlashReader
    from cloud_fpga_firmware.platform import ECP5EvalPlatform
    from cloud_fpga_firmware.soc import CloudFPGASoC

    platform = ECP5EvalPlatform()
    spec = SpiflashSpec(reader=True, has_mode=True, has_status=True)
    soc = CloudFPGASoC(platform, spiflash=spec)
    usr = [
        s
        for s in soc._fragment.specials
        if isinstance(s, Instance) and s.of == "USRMCLK"
    ]
    assert len(usr) == 1
    assert isinstance(soc.user.flashreader, SpiFlashReader)
    assert isinstance(soc.user.flashguard, SpiFlashGuard)
    inst = next(
        s
        for s in soc.user._fragment.specials
        if isinstance(s, Instance) and s.of == "user_design"
    )
    names = {item.name for item in inst.items}
    assert set(READER_PORTS) <= names
    assert not {"spiflash_cs_n", "spiflash_dq_o"} & names
    # The guard's registers are in cd_sys (the fixed control clock).
    frag = soc.user.flashguard.get_fragment()
    assert set(frag.sync) == {"sys"}
