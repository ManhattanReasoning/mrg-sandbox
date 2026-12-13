"""End to end in Icarus Verilog: examples/spiflash_read behind the real guard.

The example design (plain Verilog, through the Wishbone contract), the
SpiFlashGuard converted from Migen to Verilog, and a behavioural flash model
with an 8 ns clock-to-output delay at a 50 MHz user clock. Checks that the
example reads the JEDEC id and data, and that write commands are refused and
never reach the model complete.

Needs migen, yosys (export check) and iverilog; self-skips without them.
"""

import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("migen")
pytestmark = pytest.mark.skipif(
    shutil.which("iverilog") is None or shutil.which("vvp") is None,
    reason="iverilog not installed",
)

REPO = Path(__file__).resolve().parents[3]
EXAMPLE = REPO / "examples" / "spiflash_read" / "design.v"

FLASH_MODEL = r"""
`timescale 1ns/1ps
module flash_model(input cs_n, input sck, inout [3:0] dq);
    reg [7:0] mem [0:255];
    integer i;
    initial for (i = 0; i < 256; i = i + 1) mem[i] = (i * 7 + 3) & 8'hFF;
    reg [7:0] cmd;
    reg [31:0] shin;
    integer nbits;
    reg [23:0] addr;
    reg [7:0] out_byte;
    integer out_bit;
    reg out_en;
    reg so;
    assign dq[1] = out_en ? so : 1'bz;
    integer writes_executed;
    initial begin writes_executed = 0; out_en = 0; nbits = 0; end

    always @(negedge cs_n) begin nbits = 0; out_en = 0; end
    always @(posedge cs_n) begin
        out_en = 0;
        // A write-type command executes on CS rising at a byte boundary.
        if (nbits >= 8 && nbits % 8 == 0 &&
            (cmd == 8'h06 || cmd == 8'h02 || cmd == 8'h20 || cmd == 8'hD8 ||
             cmd == 8'hC7 || cmd == 8'h60 || cmd == 8'h01 || cmd == 8'h35)) begin
            writes_executed = writes_executed + 1;
            $display("FLASH: write command %02x executed", cmd);
        end
    end
    always @(posedge sck) if (!cs_n && dq[3] === 1'b1) begin
        shin = {shin[30:0], dq[0] === 1'b1};
        nbits = nbits + 1;
        if (nbits == 8) cmd = shin[7:0];
    end
    always @(negedge sck) if (!cs_n) begin
        if (cmd == 8'h9F && nbits >= 8) begin
            out_byte = (nbits < 16) ? 8'hC2 : (nbits < 24) ? 8'h20 : 8'h18;
            so <= #8 out_byte[7 - (nbits % 8)];
            out_en <= #8 1;
        end else if (cmd == 8'h03 && nbits >= 32) begin
            if (nbits == 32) addr = shin[23:0];
            out_byte = mem[(addr + (nbits - 32) / 8) & 8'hFF];
            so <= #8 out_byte[7 - (nbits % 8)];
            out_en <= #8 1;
        end
    end
endmodule
"""

TESTBENCH = r"""
`timescale 1ns/1ps
module tb;
    reg clk = 0, rst = 1;
    always #10 clk = ~clk;  // 50 MHz
    reg wb_cyc = 0, wb_stb = 0, wb_we = 0;
    reg [8:0] wb_adr = 0;
    reg [31:0] wb_dat_w = 0;
    wire [31:0] wb_dat_r;
    wire wb_ack;
    wire cs_n_u, sck_u, blocked;
    wire [3:0] dq_o_u, dq_oe_u, dq_i_u;
    wire pad_cs_n, pad_sck;
    wire [3:0] pad_dq_o, pad_dq_oe;
    wire [3:0] dq;
    pullup(dq[0]); pullup(dq[1]); pullup(dq[2]); pullup(dq[3]);
    genvar n;
    generate for (n = 0; n < 4; n = n + 1) begin : pads
        assign dq[n] = pad_dq_oe[n] ? pad_dq_o[n] : 1'bz;
    end endgenerate

    spiflash_read dut(
        .clk(clk), .rst(rst), .wb_cyc(wb_cyc), .wb_stb(wb_stb), .wb_we(wb_we),
        .wb_adr(wb_adr), .wb_dat_w(wb_dat_w), .wb_sel(4'hF),
        .wb_dat_r(wb_dat_r), .wb_ack(wb_ack),
        .spiflash_cs_n(cs_n_u), .spiflash_sck(sck_u),
        .spiflash_dq_o(dq_o_u), .spiflash_dq_oe(dq_oe_u),
        .spiflash_dq_i(dq_i_u), .spiflash_blocked(blocked));
    guard g(
        .sys_clk(clk), .sys_rst(rst),
        .cs_n(cs_n_u), .sck(sck_u), .dq_o(dq_o_u), .dq_oe(dq_oe_u),
        .dq_i(dq_i_u), .blocked(blocked),
        .pad_cs_n(pad_cs_n), .pad_sck(pad_sck), .pad_dq_o(pad_dq_o),
        .pad_dq_oe(pad_dq_oe), .pad_dq_i(dq));
    flash_model f(.cs_n(pad_cs_n), .sck(pad_sck), .dq(dq));

    task wb_write(input [8:0] a, input [31:0] d); begin
        @(posedge clk);
        wb_cyc <= 1; wb_stb <= 1; wb_we <= 1; wb_adr <= a; wb_dat_w <= d;
        @(posedge clk); while (!wb_ack) @(posedge clk);
        wb_cyc <= 0; wb_stb <= 0; wb_we <= 0;
    end endtask
    reg [31:0] rd;
    task wb_read(input [8:0] a); begin
        @(posedge clk); wb_cyc <= 1; wb_stb <= 1; wb_we <= 0; wb_adr <= a;
        @(posedge clk); while (!wb_ack) @(posedge clk);
        rd = wb_dat_r; wb_cyc <= 0; wb_stb <= 0;
    end endtask
    task run(input [31:0] cmd); begin
        wb_write(0, cmd);
        rd = 1;
        while (rd[0]) wb_read(0);
    end endtask

    initial begin
        repeat (4) @(posedge clk); rst <= 0;
        run(32'h69F); wb_read(2); $display("RDID %08x", rd);
        wb_write(1, 32'h000010);
        run(32'h903); wb_read(2); $display("READ %08x", rd);
        run(32'h006); wb_read(0); $display("WREN status %08x", rd);
        wb_write(1, 32'h000000);
        run(32'h0C7); wb_read(0); $display("CE status %08x", rd);
        run(32'h120); wb_read(0); $display("SE status %08x", rd);
        run(32'h135); wb_read(0); $display("EQIO status %08x", rd);
        run(32'h69F); wb_read(2); $display("RDID2 %08x", rd);
        wb_read(0); $display("STAT2 %08x", rd);
        $display("WRITES %0d", f.writes_executed);
        $finish;
    end
endmodule
"""


def test_example_reads_and_cannot_write(tmp_path):
    from migen.fhdl import verilog

    from cloud_fpga_firmware.flashguard import SpiFlashGuard

    g = SpiFlashGuard()
    ios = {
        g.cs_n, g.sck, g.dq_o, g.dq_oe, g.dq_i, g.blocked,
        g.pad_cs_n, g.pad_sck, g.pad_dq_o, g.pad_dq_oe, g.pad_dq_i,
    }  # fmt: skip
    names = {
        g.cs_n: "cs_n", g.sck: "sck", g.dq_o: "dq_o", g.dq_oe: "dq_oe",
        g.dq_i: "dq_i", g.blocked: "blocked", g.pad_cs_n: "pad_cs_n",
        g.pad_sck: "pad_sck", g.pad_dq_o: "pad_dq_o", g.pad_dq_oe: "pad_dq_oe",
        g.pad_dq_i: "pad_dq_i",
    }  # fmt: skip
    for sig, name in names.items():
        sig.name_override = name
    (tmp_path / "guard.v").write_text(str(verilog.convert(g, ios, name="guard")))
    (tmp_path / "flash.v").write_text(textwrap.dedent(FLASH_MODEL))
    (tmp_path / "tb.v").write_text(textwrap.dedent(TESTBENCH))
    subprocess.run(
        [
            "iverilog", "-g2012", "-o", str(tmp_path / "sim"),
            str(tmp_path / "tb.v"), str(tmp_path / "guard.v"),
            str(tmp_path / "flash.v"), str(EXAMPLE),
        ],
        check=True,
    )  # fmt: skip
    out = subprocess.run(
        ["vvp", "-n", str(tmp_path / "sim")], check=True, capture_output=True, text=True
    ).stdout
    lines = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
    mem = [(i * 7 + 3) & 0xFF for i in range(256)]
    assert lines["RDID"] == "001820c2", out
    want = int.from_bytes(bytes(mem[0x10:0x14]), "little")
    assert int(lines["READ"], 16) == want, out
    for cmd in ("WREN", "CE", "SE", "EQIO"):
        assert int(lines[cmd].split()[-1], 16) & 2, f"{cmd} not refused: {out}"
    # The guard and the design recover: the next read works, not flagged.
    assert lines["RDID2"] == "001820c2", out
    assert int(lines["STAT2"], 16) == 0, out
    assert lines["WRITES"] == "0", out
    assert "executed" not in out


def test_example_passes_the_export_checks(tmp_path):
    if shutil.which("yosys") is None:
        pytest.skip("yosys not installed")
    from cloud_fpga_firmware.export import export_verilog_design
    from cloud_fpga_firmware.spiflash import SpiflashSpec, read_spiflash_spec

    out = export_verilog_design(str(EXAMPLE), str(tmp_path / "o"))
    assert read_spiflash_spec(out) == SpiflashSpec(enabled=True, has_blocked=True)
