"""SpiFlashReader + SpiFlashGuard against a flash model, in Icarus Verilog.

The reader (converted from Migen, user side in cd_user, engine in cd_sys at
the SoC's real 49.846 MHz) behind the guard, the pads with I/O delays and
pull-ups, and the behavioural MX25L12833F of flash_rtl.py with an 8 ns
clock-to-output delay. Covers QE = 0 (READ 0x03 fallback) and QE = 1 (QREAD
0x6B), user clocks slower and faster than cd_sys, back-pressure, many
burst lengths and addresses, a flash that is busy at start-up, and the I/O
delay margin. Every run also checks, on what the model saw, that only the
reader's four commands ever completed, that no write-type command executed,
that HOLD#/WP# never went low while QE = 0, and that the model and the FPGA
never drove a line at once. Prints the throughput it measures.

Needs migen and iverilog; self-skips without them.
"""

import random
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
from flash_rtl import FLASH_MODEL, reader_top_verilog  # noqa: E402

from cloud_fpga_firmware.flashreader import (  # noqa: E402
    MODE_QUAD,
    MODE_SINGLE,
    READER_COMMANDS,
)

SYS_PERIOD_NS = 1e9 / 49_846_154  # the PLL's real CLKOP (648 MHz / 13)

TESTBENCH = r"""
`timescale 1ns/1ps
module tb;
    parameter real USER_PERIOD = 20.0;
    parameter real SYS_PERIOD = 20.062;
    parameter real OUT_DELAY = 4.0;   // FPGA output buffer + board, each way
    parameter real IN_DELAY = 2.0;
    parameter QE = 0;
    parameter WIP_READS = 0;
    parameter ACK_EVERY = 1;          // 1: ack every byte at once; n: 1 in n cycles
    reg sys_clk = 0, user_clk = 0, sys_rst = 0, user_rst = 0;
    always #(SYS_PERIOD / 2) sys_clk = ~sys_clk;
    always #(USER_PERIOD / 2) user_clk = ~user_clk;

    reg start = 0;
    reg [23:0] addr = 0, length = 0;
    wire ready, valid;
    wire [7:0] data, status;
    wire [1:0] mode;
    reg ack = 0;
    wire pad_cs_n, pad_sck;
    wire [3:0] pad_dq_o, pad_dq_oe, pad_dq_i;
    wire cs_d, sck_d;
    wire [3:0] dq;
    pullup(dq[0]); pullup(dq[1]); pullup(dq[2]); pullup(dq[3]);
    assign #(OUT_DELAY) cs_d = pad_cs_n;
    assign #(OUT_DELAY) sck_d = pad_sck;
    wire [3:0] oe_d, o_d;
    assign #(OUT_DELAY) oe_d = pad_dq_oe;
    assign #(OUT_DELAY) o_d = pad_dq_o;
    genvar n;
    generate for (n = 0; n < 4; n = n + 1) begin : pads
        assign dq[n] = oe_d[n] ? o_d[n] : 1'bz;
    end endgenerate
    assign #(IN_DELAY) pad_dq_i = dq;

    reader_top dut(
        .sys_clk(sys_clk), .sys_rst(sys_rst), .user_clk(user_clk), .user_rst(user_rst),
        .start(start), .addr(addr), .length(length), .ready(ready),
        .data(data), .valid(valid), .ack(ack), .mode(mode), .status(status),
        .pad_cs_n(pad_cs_n), .pad_sck(pad_sck), .pad_dq_o(pad_dq_o),
        .pad_dq_oe(pad_dq_oe), .pad_dq_i(pad_dq_i));
    qflash #(.QE(QE), .WIP_READS(WIP_READS))
        f(.cs_n(cs_d), .sck(sck_d), .dq(dq), .fpga_oe(oe_d));

    integer errors = 0, got = 0, ackc = 0;
    reg [23:0] want_addr;
    reg [23:0] want_len;
    real t0, t1;
    function [7:0] exp_byte(input [23:0] a);
        reg [15:0] i;
        begin i = a[15:0]; exp_byte = (i * 7 + 3) ^ (i >> 8); end
    endfunction

    // Consumer: pops bytes (every ACK_EVERY-th cycle) and checks them.
    always @(posedge user_clk) begin
        ackc = (ackc + 1) % ACK_EVERY;
        ack <= (ackc == 0);
        if (valid && ack) begin
            if (data !== exp_byte(want_addr + got)) begin
                if (errors < 10)
                    $display("MISMATCH at %06x: got %02x want %02x",
                             want_addr + got, data, exp_byte(want_addr + got));
                errors = errors + 1;
            end
            got = got + 1;
            if (got == want_len) t1 = $realtime;
        end
    end

    task burst(input [23:0] a, input [23:0] l); begin
        while (!ready) @(posedge user_clk);
        want_addr = a; want_len = l; got = 0;
        @(posedge user_clk);
        start <= 1; addr <= a; length <= l;
        @(posedge user_clk);
        start <= 0;
        t0 = $realtime;
        while (got < l) @(posedge user_clk);
        $display("BURST %06x %0d %0.3f", a, l, t1 - t0);
    end endtask

    integer j;
    initial begin
        while (mode == 0) @(posedge user_clk);
        $display("MODE %0d", mode);
        $display("STATUS %02x", status);
        @BURSTS@
        repeat (20) @(posedge sys_clk);
        $display("ERRORS %0d", errors);
        $display("WRITES %0d", f.writes_executed);
        $display("HOLDLOW %0d", f.hold_low);
        $display("WPLOW %0d", f.wp_low);
        $display("CONTENTION %0d", f.contention);
        $display("QUADNOQE %0d", f.quad_without_qe);
        for (j = 0; j < 256; j = j + 1)
            if (f.cmd_count[j] != 0) $display("CMD %02x %0d", j, f.cmd_count[j]);
        $finish;
    end
    initial begin #50000000; $display("TIMEOUT"); $finish; end
endmodule
"""


def _run(tmp_path, bursts, **params):
    rtl = tmp_path / "reader.v"
    if not rtl.exists():
        rtl.write_text(reader_top_verilog())
        (tmp_path / "flash.v").write_text(textwrap.dedent(FLASH_MODEL))
    calls = "\n        ".join(f"burst(24'h{a:06x}, {n});" for a, n in bursts)
    (tmp_path / "tb.v").write_text(
        textwrap.dedent(TESTBENCH).replace("@BURSTS@", calls)
    )
    defs = []
    params.setdefault("SYS_PERIOD", SYS_PERIOD_NS)
    for k, v in params.items():
        defs += ["-P", f"tb.{k}={v}"]
    sim = tmp_path / "sim"
    subprocess.run(
        ["iverilog", "-g2012", "-o", str(sim), *defs,
         str(tmp_path / "tb.v"), str(rtl), str(tmp_path / "flash.v")],
        check=True,
    )  # fmt: skip
    out = subprocess.run(
        ["vvp", "-n", str(sim)], check=True, capture_output=True, text=True
    ).stdout
    assert "TIMEOUT" not in out, out[-2000:]
    res = {"bursts": [], "cmds": {}}
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "BURST":
            res["bursts"].append((int(parts[1], 16), int(parts[2]), float(parts[3])))
        elif parts[0] == "CMD":
            res["cmds"][int(parts[1], 16)] = int(parts[2])
        elif parts[0] in {"MODE", "ERRORS", "WRITES", "HOLDLOW", "WPLOW",
                          "CONTENTION", "QUADNOQE"}:  # fmt: skip
            res[parts[0]] = int(parts[1])
        elif parts[0] == "STATUS":
            res["STATUS"] = int(parts[1], 16)
    res["out"] = out
    return res


def _check_safe(res):
    out = res["out"]
    assert res["ERRORS"] == 0, out[-3000:]
    assert res["WRITES"] == 0, out
    assert set(res["cmds"]) <= READER_COMMANDS, res["cmds"]
    assert res["CONTENTION"] == 0, out
    assert res["QUADNOQE"] == 0, out
    assert res["HOLDLOW"] == 0 and res["WPLOW"] == 0, out


def _mbps(res, n):
    return [n / ns * 1e3 for a, length, ns in res["bursts"] if length == n]


@pytest.mark.parametrize("qe", [0, 1])
def test_reads_in_the_mode_the_flash_allows(tmp_path, qe):
    bursts = [(0x000000, 1), (0x000010, 2), (0x0000FF, 3), (0x001234, 17),
              (0x00FFF0, 64), (0x000000, 4096)]  # fmt: skip
    res = _run(tmp_path, bursts, QE=qe)
    _check_safe(res)
    assert res["MODE"] == (MODE_QUAD if qe else MODE_SINGLE)
    assert res["STATUS"] == (0x40 if qe else 0x00)
    assert len(res["bursts"]) == len(bursts)
    # One RSTEN and one RDSR at start-up, one read command per burst.
    want_cmd = 0x6B if qe else 0x03
    assert res["cmds"] == {0x66: 1, 0x05: 1, want_cmd: len(bursts)}
    if qe:
        assert res["HOLDLOW"] == 0  # (only counted with QE = 0)


@pytest.mark.parametrize("qe", [0, 1])
def test_throughput(tmp_path, qe, capsys):
    n = 65536
    res = _run(tmp_path, [(0x000000, n)], QE=qe)
    _check_safe(res)
    (mbps,) = _mbps(res, n)
    with capsys.disabled():
        print(f"\n[flashreader] QE={qe} {n} B in sim: {mbps:.2f} MB/s")
    # SCK = sys / 2: quad moves a byte every 4 sys cycles, single every 16.
    ideal = 49.846e6 / (4 if qe else 16) / 1e6
    assert 0.97 * ideal < mbps <= ideal


@pytest.mark.parametrize(
    "user_period,ack_every", [(100.0, 1), (7.5, 1), (20.0, 5), (13.0, 3)]
)
def test_user_clocks_and_back_pressure(tmp_path, user_period, ack_every):
    rng = random.Random(user_period * 100 + ack_every)
    bursts = [(rng.randrange(0, 1 << 24), rng.randrange(1, 300)) for _ in range(12)]
    res = _run(tmp_path, bursts, QE=1, USER_PERIOD=user_period, ACK_EVERY=ack_every)
    _check_safe(res)
    assert len(res["bursts"]) == len(bursts)


def test_waits_out_a_busy_flash_at_start_up(tmp_path):
    res = _run(tmp_path, [(0x40, 8)], QE=1, WIP_READS=5)
    _check_safe(res)
    assert res["MODE"] == MODE_QUAD
    assert res["cmds"][0x05] == 6


@pytest.mark.parametrize("delay", [4.0, 5.0])
def test_io_delay_margin(tmp_path, delay):
    """Round trip OUT + 8 ns + IN up to 18 ns still samples correctly."""
    res = _run(tmp_path, [(0x123, 600)], QE=1, OUT_DELAY=delay, IN_DELAY=delay)
    _check_safe(res)
