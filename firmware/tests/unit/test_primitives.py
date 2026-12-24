"""The build refuses user designs that reach pins themselves (primitives.py).

A design that instantiated USRMCLK, or an I/O buffer LOC'd onto the flash
pins, could write the shared SPI flash without going through the guard.
These designs must fail at export (both languages) and at the SoC stage.
Needs yosys (self-skips without it); the SoC-stage test also needs LiteX.
"""

import shutil
import subprocess
import textwrap

import pytest

from cloud_fpga_firmware.primitives import (
    ALLOWED_PRIMITIVES,
    REFUSED_PRIMITIVES,
    PrimitiveError,
    check_rtlil,
    check_user_design,
)

pytestmark = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="yosys not installed"
)

_WB = """
    input  wire clk, input wire rst,
    input  wire wb_cyc, input wire wb_stb, input wire wb_we,
    input  wire [8:0] wb_adr, input wire [31:0] wb_dat_w,
    input  wire [3:0] wb_sel,
    output reg [31:0] wb_dat_r, output reg wb_ack"""


def _design(tmp_path, body, extra="", suffix=".v"):
    path = tmp_path / ("design" + suffix)
    path.write_text(
        textwrap.dedent(
            f"""
            module top({_WB});
                wire leak;
                always @(posedge clk) begin
                    wb_ack <= wb_cyc && wb_stb;
                    wb_dat_r <= {{31'b0, leak}};
                end
            {body}
            endmodule
            {extra}
            """
        )
    )
    return path


# Each attack uses what it instantiates (feeds an output into wb_dat_r
# through `leak`), so
# yosys cannot optimise it away before the check sees it.
ATTACKS = {
    "usrmclk": (
        "USRMCLK u (.USRMCLKI(clk), .USRMCLKTS(1'b0));",
        "",
        "USRMCLK",
    ),
    "usrmclk_in_submodule": (
        "sub s (.c(clk));",
        "module sub(input c); USRMCLK u (.USRMCLKI(c), .USRMCLKTS(1'b0)); endmodule",
        "USRMCLK",
    ),
    "escaped_name": (
        "\\USRMCLK  u (.USRMCLKI(clk), .USRMCLKTS(1'b0));",
        "",
        "USRMCLK",
    ),
    "trellis_io_loc_on_flash_cs": (
        "wire o;\n"
        '(* LOC="R2", IO_TYPE="LVCMOS33" *) '
        "TRELLIS_IO #(.DIR(\"BIDIR\")) cs (.B(), .I(wb_we), .T(1'b0), .O(o));\n"
        "assign leak = o;",
        "",
        "TRELLIS_IO",
    ),
    "output_buffer": (
        "(* keep *) OB ob (.I(wb_we), .O());",
        "",
        "OB",
    ),
    "bidir_buffer": (
        "wire o; BB bb (.I(wb_we), .T(1'b0), .O(o), .B());\n"
        "assign leak = o;",
        "",
        "BB",
    ),
    "jtag": (
        "wire t; JTAGG j (.JTCK(t)); assign leak = t;",
        "",
        "JTAGG",
    ),
    "gsr": ("GSR g (.GSR(rst));", "", "GSR"),
    "blackbox_unknown": (
        "wire e; SEDGA s (.SEDENABLE(1'b1), .SEDERR(e));\n"
        "assign leak = e;",
        "(* blackbox *) module SEDGA(input SEDENABLE, output SEDERR); endmodule",
        "SEDGA",
    ),
    "shadow_module": (
        "wire o; USRMCLK u (.USRMCLKI(clk), .USRMCLKTS(1'b0), .o(o));\n"
        "assign leak = o;",
        "module USRMCLK(input USRMCLKI, input USRMCLKTS, output o);"
        " assign o = USRMCLKI; endmodule",
        "USRMCLK",
    ),
    "loc_on_wire": (
        '(* LOC="W2", keep *) wire w = wb_we;\n'
        "assign leak = w;",
        "",
        "LOC",
    ),
}


@pytest.mark.parametrize("name", sorted(ATTACKS))
def test_refused_at_check(tmp_path, name):
    body, extra, match = ATTACKS[name]
    path = _design(tmp_path, body, extra)
    with pytest.raises(PrimitiveError, match=match):
        check_user_design(path)


@pytest.mark.parametrize("name", sorted(ATTACKS))
def test_refused_at_verilog_export(tmp_path, name):
    from cloud_fpga_firmware.export import export_verilog_design

    body, extra, match = ATTACKS[name]
    path = _design(tmp_path, body, extra)
    with pytest.raises((SystemExit, subprocess.CalledProcessError)) as exc:
        export_verilog_design(str(path), str(tmp_path / "o"))
    # yosys itself may reject a design first (e.g. one redefining a library
    # cell); a refusal by the check names what it refused.
    if exc.type is SystemExit:
        assert "Refused design" in str(exc.value) and match in str(exc.value)


@pytest.mark.parametrize("name", sorted(ATTACKS))
def test_refused_at_systemverilog_export(tmp_path, name):
    """The same designs as .sv, read by yosys-slang instead of read_verilog."""
    from cloud_fpga_firmware.export import export_verilog_design

    body, extra, match = ATTACKS[name]
    path = _design(tmp_path, body, extra, suffix=".sv")
    with pytest.raises((SystemExit, subprocess.CalledProcessError)) as exc:
        export_verilog_design(str(path), str(tmp_path / "o"))
    if exc.type is SystemExit:
        assert "Refused design" in str(exc.value) and match in str(exc.value)


@pytest.mark.parametrize("name", ["usrmclk", "output_buffer", "bidir_buffer", "jtag"])
def test_systemverilog_primitive_reaches_the_check(tmp_path, name):
    """slang must keep an ECP5 primitive as an instance, not elaborate yosys's
    simulation model of it into plain logic that the check cannot see."""
    from cloud_fpga_firmware.export import export_verilog_design

    body, extra, match = ATTACKS[name]
    path = _design(tmp_path, body, extra, suffix=".sv")
    with pytest.raises(SystemExit, match=f"Refused design.*{match}"):
        export_verilog_design(str(path), str(tmp_path / "o"))


def test_systemverilog_parameterised_primitives_export(tmp_path):
    """A .sv design can instantiate fabric primitives with parameters set."""
    from cloud_fpga_firmware.export import export_verilog_design

    body = """
    wire [35:0] q;
    DP16KD #(.DATA_WIDTH_A(9), .DATA_WIDTH_B(9))
        ram (.CLKA(clk), .CLKB(clk), .DOB0(leak));
    wire z;
    (* keep *) LUT4 #(.INIT(16'h8000))
        l (.A(wb_we), .B(wb_cyc), .C(wb_stb), .D(rst), .Z(z));
    """
    path = _design(tmp_path, body, suffix=".sv")
    out = open(export_verilog_design(str(path), str(tmp_path / "o"))).read()
    assert "DP16KD" in out and ".DATA_WIDTH_A(32'd9)" in out
    # LUT4 stays a primitive instance rather than being elaborated from its model.
    assert "LUT4" in out and "module LUT4" not in out


def test_allowed_fabric_primitives_pass(tmp_path):
    body = """
    wire [35:0] q;
    DP16KD #(.DATA_WIDTH_A(36)) ram (.CLKA(clk), .CLKB(clk));
    MULT18X18D mul (.CLK0(clk));
    wire pclk;
    EHXPLLL #(.CLKI_DIV(1)) pll (.CLKI(clk), .CLKOP(pclk));
    OSCG osc ();
    sub s (.c(clk));
    """
    extra = "module sub(input c); reg r; always @(posedge c) r <= ~r; endmodule"
    check_user_design(_design(tmp_path, body, extra))


def test_interned_rtlil_is_refused():
    """Yosys 0.71+ writes cells as `cell $pub@2 $pub@1` unless -readable;
    a dump like that must fail the check, not pass as all-internal cells."""
    rtlil = (
        "module \\top\n"
        "  cell $pub@1058 $pub@1057  # \\USRMCLK  # \\u\n"
        "  end\n"
        "end\n"
    )
    with pytest.raises(PrimitiveError, match="interned"):
        check_rtlil(rtlil)


def test_allowlist_and_refused_are_disjoint():
    assert not ALLOWED_PRIMITIVES & set(REFUSED_PRIMITIVES)
    assert "USRMCLK" in REFUSED_PRIMITIVES and "TRELLIS_IO" in REFUSED_PRIMITIVES


def test_refused_at_amaranth_export(tmp_path):
    pytest.importorskip("amaranth")
    from cloud_fpga_firmware.export import export_user_design

    path = tmp_path / "design.py"
    path.write_text(
        textwrap.dedent(
            """
            from amaranth.hdl import Elaboratable, Instance, Module, Signal, ClockSignal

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

                def elaborate(self, platform):
                    m = Module()
                    m.d.sync += self.wb_ack.eq(self.wb_cyc & self.wb_stb)
                    m.submodules.mclk = Instance(
                        "USRMCLK", i_USRMCLKI=ClockSignal(), i_USRMCLKTS=0
                    )
                    return m
            """
        )
    )
    with pytest.raises(SystemExit, match="USRMCLK"):
        export_user_design(str(path), str(tmp_path / "o"))


def test_refused_at_soc_stage(tmp_path):
    """build_soc checks again before LiteX sees the design (the export stage
    runs user Python, so it cannot be the only gate)."""
    pytest.importorskip("litex")
    from cloud_fpga_firmware.soc import build_soc

    body, extra, _ = ATTACKS["usrmclk"]
    path = _design(tmp_path, body, extra)
    text = path.read_text().replace("module top(", "module user_design(")
    path.write_text(text)
    with pytest.raises(PrimitiveError, match="USRMCLK"):
        build_soc(str(path), build_dir=str(tmp_path / "b"), compile_gateware=False)


def test_refused_at_etherbone_soc_stage(tmp_path):
    """build_eb_soc (MRG_PLATFORM=etherbone) runs the same authoritative
    check before LiteX sees the design."""
    pytest.importorskip("litex")
    pytest.importorskip("liteeth")
    from cloud_fpga_firmware.eb_soc import build_eb_soc

    body, extra, _ = ATTACKS["usrmclk"]
    path = _design(tmp_path, body, extra)
    text = path.read_text().replace("module top(", "module user_design(")
    path.write_text(text)
    with pytest.raises(PrimitiveError, match="USRMCLK"):
        build_eb_soc(str(path), str(tmp_path / "b"), compile_gateware=False)
