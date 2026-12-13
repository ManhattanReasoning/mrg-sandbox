"""End to end in Icarus Verilog: examples/spiflash_quad behind the platform's
read engine and guard, against the flash model, with QE = 0 and QE = 1.

Through the example's Wishbone registers: the engine's mode and status,
a kept read popped word by word and compared byte for byte, and a sink read
whose count, sum and checksum match the model's contents.

Needs migen, yosys (export check) and iverilog; self-skips without them.
"""

import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("migen")
pytestmark = pytest.mark.skipif(
    shutil.which("iverilog") is None or shutil.which("vvp") is None,
    reason="iverilog not installed",
)

sys.path.insert(0, str(Path(__file__).parent))
from flash_rtl import FLASH_MODEL, expected_byte, reader_top_verilog  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
EXAMPLE = REPO / "examples" / "spiflash_quad" / "design.v"

TESTBENCH = r"""
`timescale 1ns/1ps
module tb;
    parameter QE = 0;
    reg sys_clk = 0, user_clk = 0, rst = 1;
    always #10.031 sys_clk = ~sys_clk;
    always #10 user_clk = ~user_clk;
    reg wb_cyc = 0, wb_stb = 0, wb_we = 0;
    reg [8:0] wb_adr = 0;
    reg [31:0] wb_dat_w = 0;
    wire [31:0] wb_dat_r;
    wire wb_ack;
    wire start, ready, valid, ack;
    wire [23:0] addr, length;
    wire [7:0] data, status;
    wire [1:0] mode;
    wire pad_cs_n, pad_sck;
    wire [3:0] pad_dq_o, pad_dq_oe, dq;
    pullup(dq[0]); pullup(dq[1]); pullup(dq[2]); pullup(dq[3]);
    genvar n;
    generate for (n = 0; n < 4; n = n + 1) begin : pads
        assign #3 dq[n] = pad_dq_oe[n] ? pad_dq_o[n] : 1'bz;
    end endgenerate
    wire cs_d, sck_d;
    wire [3:0] oe_d;
    assign #3 cs_d = pad_cs_n;
    assign #3 sck_d = pad_sck;
    assign #3 oe_d = pad_dq_oe;

    spiflash_quad dut(
        .clk(user_clk), .rst(rst), .wb_cyc(wb_cyc), .wb_stb(wb_stb), .wb_we(wb_we),
        .wb_adr(wb_adr), .wb_dat_w(wb_dat_w), .wb_sel(4'hF),
        .wb_dat_r(wb_dat_r), .wb_ack(wb_ack),
        .spiflash_rd_start(start), .spiflash_rd_addr(addr), .spiflash_rd_len(length),
        .spiflash_rd_ready(ready), .spiflash_rd_data(data), .spiflash_rd_valid(valid),
        .spiflash_rd_ack(ack), .spiflash_rd_mode(mode), .spiflash_rd_status(status));
    reader_top r(
        .sys_clk(sys_clk), .sys_rst(1'b0), .user_clk(user_clk), .user_rst(1'b0),
        .start(start), .addr(addr), .length(length), .ready(ready),
        .data(data), .valid(valid), .ack(ack), .mode(mode), .status(status),
        .pad_cs_n(pad_cs_n), .pad_sck(pad_sck), .pad_dq_o(pad_dq_o),
        .pad_dq_oe(pad_dq_oe), .pad_dq_i(dq));
    qflash #(.QE(QE)) f(.cs_n(cs_d), .sck(sck_d), .dq(dq), .fpga_oe(oe_d));

    task wb_write(input [8:0] a, input [31:0] d); begin
        @(posedge user_clk);
        wb_cyc <= 1; wb_stb <= 1; wb_we <= 1; wb_adr <= a; wb_dat_w <= d;
        @(posedge user_clk); while (!wb_ack) @(posedge user_clk);
        wb_cyc <= 0; wb_stb <= 0; wb_we <= 0;
    end endtask
    reg [31:0] rd;
    task wb_read(input [8:0] a); begin
        @(posedge user_clk); wb_cyc <= 1; wb_stb <= 1; wb_we <= 0; wb_adr <= a;
        @(posedge user_clk); while (!wb_ack) @(posedge user_clk);
        rd = wb_dat_r; wb_cyc <= 0; wb_stb <= 0;
    end endtask
    task wait_done; begin rd = 8; while (rd[3]) wb_read(0); end endtask

    integer i, words, avail;
    initial begin
        repeat (4) @(posedge user_clk); rst <= 0;
        rd = 0; while (rd[1:0] == 0 || !rd[2]) wb_read(0);
        $display("STAT %08x", rd);
        // Keep mode: 2000 bytes at 0x1FF3, popped as they come (the
        // design's 255-word buffer fills, so the engine must pause).
        wb_write(1, 32'h001FF3); wb_write(2, 2000); wb_write(0, 0);
        words = 0;
        while (words < 500) begin
            wb_read(8);
            avail = rd;
            for (i = 0; i < avail; i = i + 1) begin
                wb_read(7); $display("WORD %08x", rd); words = words + 1;
            end
        end
        wait_done;
        // Sink mode: 40000 bytes at 0x00F000.
        wb_write(1, 32'h00F000); wb_write(2, 40000); wb_write(0, 1);
        wait_done;
        wb_read(3); $display("CYCLES %0d", rd);
        wb_read(4); $display("BYTES %0d", rd);
        wb_read(5); $display("SUM %08x", rd);
        wb_read(6); $display("CHK %08x", rd);
        $display("WRITES %0d", f.writes_executed);
        $display("CONTENTION %0d", f.contention);
        $finish;
    end
    initial begin #40000000; $display("TIMEOUT"); $finish; end
endmodule
"""


def _sim(tmp_path, qe):
    (tmp_path / "reader.v").write_text(reader_top_verilog())
    (tmp_path / "flash.v").write_text(textwrap.dedent(FLASH_MODEL))
    (tmp_path / "tb.v").write_text(textwrap.dedent(TESTBENCH))
    subprocess.run(
        ["iverilog", "-g2012", "-P", f"tb.QE={qe}", "-o", str(tmp_path / "sim"),
         str(tmp_path / "tb.v"), str(tmp_path / "reader.v"),
         str(tmp_path / "flash.v"), str(EXAMPLE)],
        check=True,
    )  # fmt: skip
    return subprocess.run(
        ["vvp", "-n", str(tmp_path / "sim")], check=True, capture_output=True, text=True
    ).stdout


def checksums(start, n):
    s = c = 0
    for k in range(n):
        b = expected_byte(start + k)
        s = (s + b) & 0xFFFFFFFF
        c = (((c << 1) | (c >> 31)) & 0xFFFFFFFF) ^ b
    return s, c


@pytest.mark.parametrize("qe", [0, 1])
def test_quad_example(tmp_path, qe):
    out = _sim(tmp_path, qe)
    assert "TIMEOUT" not in out, out[-2000:]
    vals = {}
    words = []
    for line in out.splitlines():
        key, _, value = line.partition(" ")
        if key == "WORD":
            words.append(int(value, 16))
        elif key:
            vals[key] = value
    stat = int(vals["STAT"], 16)
    assert stat & 3 == (2 if qe else 1)
    assert (stat >> 8) & 0xFF == (0x40 if qe else 0)
    got = b"".join(w.to_bytes(4, "little") for w in words)[:2000]
    assert got == bytes(expected_byte(0x1FF3 + k) for k in range(2000))
    assert int(vals["BYTES"]) == 40000
    s, c = checksums(0xF000, 40000)
    assert int(vals["SUM"], 16) == s and int(vals["CHK"], 16) == c
    mbps = 40000 / (int(vals["CYCLES"]) / 50e6) / 1e6
    assert mbps > (12.0 if qe else 3.0), mbps
    assert vals["WRITES"] == "0" and vals["CONTENTION"] == "0"


def test_example_passes_the_export_checks(tmp_path):
    if shutil.which("yosys") is None:
        pytest.skip("yosys not installed")
    from cloud_fpga_firmware.export import export_verilog_design
    from cloud_fpga_firmware.spiflash import SpiflashSpec, read_spiflash_spec

    out = export_verilog_design(str(EXAMPLE), str(tmp_path / "o"))
    assert read_spiflash_spec(out) == SpiflashSpec(
        reader=True, has_mode=True, has_status=True
    )
