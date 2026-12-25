"""Regression test: an initial loop longer than 4000 passes still builds.

Yosys 0.72 added a default limit of 4000 unrolled iterations per ``for`` loop,
so a design clearing a 4800-entry framebuffer in an ``initial`` block (the
SDK's vga_pong example) failed with "loop variable \\i exceeds unroll limit
4000". Every read of a user's Verilog passes ``-unroll-limit`` now: the
export (port inspection and the exported netlist), the primitive check, and
``mrg_build``'s own synth.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "firmware" / "src"))

from mrg_build import toolchain  # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("yosys", path=toolchain._env()["PATH"]) is None,
    reason="oss-cad-suite not installed",
)

DEPTH = 4800

DESIGN = f"""
module top(input clk, input [12:0] a, input we, input [7:0] d, output reg [7:0] q);
    reg [7:0] mem [0:{DEPTH - 1}];
    integer i;
    initial begin
        for (i = 0; i < {DEPTH}; i = i + 1) mem[i] = 8'h00;
    end
    always @(posedge clk) begin
        if (we) mem[a] <= d;
        q <= mem[a];
    end
endmodule
"""


# vga_pong's shape: the loop is in a parameterised submodule, which
# ``hierarchy`` re-elaborates after the ECP5 cell library has been read. A
# ``read_verilog -unroll-limit`` option alone is reset by that second read.
PARAM_DESIGN = f"""
module fb #(parameter DEPTH = 16) (
    input clk, input [12:0] a, input we, input [7:0] d, output reg [7:0] q
);
    reg [7:0] mem [0:DEPTH - 1];
    integer i;
    initial for (i = 0; i < DEPTH; i = i + 1) mem[i] = 8'h00;
    always @(posedge clk) begin
        if (we) mem[a] <= d;
        q <= mem[a];
    end
endmodule
module top(input clk, input [12:0] a, input we, input [7:0] d, output [7:0] q);
    fb #(.DEPTH({DEPTH})) u (.clk(clk), .a(a), .we(we), .d(d), .q(q));
endmodule
"""


@pytest.mark.parametrize("design", [DESIGN, PARAM_DESIGN], ids=["flat", "param"])
def test_mrg_build_synth_reads_a_long_initial_loop(tmp_path, design):
    src = tmp_path / "in.v"
    src.write_text(design)
    _, cells, log = toolchain._yosys_synth(src, "top", tmp_path)
    assert "exceeds unroll limit" not in log
    assert cells.get("DP16KD", 0) >= 1


@pytest.mark.parametrize("design", [DESIGN, PARAM_DESIGN], ids=["flat", "param"])
def test_export_reads_a_long_initial_loop(tmp_path, design):
    from cloud_fpga_firmware import export

    src = tmp_path / "in.v"
    src.write_text(design)
    ports = export._module_ports(str(src), top="top")
    assert set(ports["top"]) == {"clk", "a", "we", "d", "q"}
    # The exported netlist: library read, then hierarchy, as in a real build.
    script = tmp_path / "export.ys"
    script.write_text(
        export._read_verilog(str(src), top="top")
        + export._READ_ECP5_CELLS
        + "hierarchy -check -top top\nproc\n"
    )
    proc = subprocess.run(
        ["yosys", "-q", "-s", str(script)], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
