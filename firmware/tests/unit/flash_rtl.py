"""Test support: the SpiFlashReader + SpiFlashGuard pair as Verilog, and a
behavioural quad-capable model of the board's flash (MX25L12833F).

Shared by test_flashreader.py (Icarus simulations) and test_flashreader_formal.py
(SymbiYosys). Not a test module itself.
"""

from migen import Module
from migen.fhdl import verilog

from cloud_fpga_firmware.flashguard import SpiFlashGuard
from cloud_fpga_firmware.flashreader import SpiFlashReader, SpiFlashReaderCore


class ReaderTop(Module):
    """SpiFlashReader (user side in cd_user, engine in cd_sys) behind a
    SpiFlashGuard in cd_sys, exactly as soc.py wires them."""

    def __init__(self, **reader_args):
        self.submodules.reader = r = SpiFlashReader(**reader_args)
        self.submodules.guard = g = SpiFlashGuard()
        self.comb += [
            g.cs_n.eq(r.cs_n),
            g.sck.eq(r.sck),
            g.dq_o.eq(r.dq_o),
            g.dq_oe.eq(r.dq_oe),
            r.dq_i.eq(g.dq_i),
        ]


class CoreTop(Module):
    """The cd_sys engine behind the guard, its request and stream ports and
    the pad side exposed: what the formal proof runs on."""

    def __init__(self, **core_args):
        self.submodules.core = c = SpiFlashReaderCore(**core_args)
        self.submodules.guard = g = SpiFlashGuard()
        self.comb += [
            g.cs_n.eq(c.cs_n),
            g.sck.eq(c.sck),
            g.dq_o.eq(c.dq_o),
            g.dq_oe.eq(c.dq_oe),
            c.dq_i.eq(g.dq_i),
        ]


def _name(signals):
    for sig, name in signals.items():
        sig.name_override = name
    return set(signals)


def reader_top_verilog(**reader_args) -> str:
    t = ReaderTop(**reader_args)
    r, g = t.reader, t.guard
    ios = _name({
        r.start: "start", r.addr: "addr", r.length: "length", r.ready: "ready",
        r.data: "data", r.valid: "valid", r.ack: "ack", r.mode: "mode",
        r.status: "status", g.pad_cs_n: "pad_cs_n", g.pad_sck: "pad_sck",
        g.pad_dq_o: "pad_dq_o", g.pad_dq_oe: "pad_dq_oe", g.pad_dq_i: "pad_dq_i",
    })  # fmt: skip
    return str(verilog.convert(t, ios, name="reader_top"))


def core_top_verilog(**core_args) -> str:
    t = CoreTop(**core_args)
    c, g = t.core, t.guard
    ios = _name({
        c.start: "start", c.addr: "addr", c.length: "length", c.idle: "idle",
        c.room: "room", c.data: "data", c.data_valid: "data_valid",
        c.mode: "mode", c.status: "status", g.blocked: "blocked",
        g.pad_cs_n: "pad_cs_n", g.pad_sck: "pad_sck", g.pad_dq_o: "pad_dq_o",
        g.pad_dq_oe: "pad_dq_oe", g.pad_dq_i: "pad_dq_i",
    })  # fmt: skip
    return str(verilog.convert(t, ios, name="core_top"))


# A behavioural MX25L12833F, SPI mode 0, enough of it for the reader:
# RSTEN/RST, RDSR, READ (03), QREAD (6B, 8 dummy clocks, needs QE). Output
# changes THO after a falling SCK edge (to X) and settles TV after it.
# Counts everything the tests check: commands seen (8 full edges), write-type
# commands executed, HOLD#/WP# low while QE = 0, contention (the model and
# the FPGA driving one line), QREAD without QE.
FLASH_MODEL = r"""
`timescale 1ns/1ps
module qflash #(parameter QE = 0, parameter real TV = 8.0, parameter real THO = 1.0,
                parameter WIP_READS = 0)
               (input cs_n, input sck, inout [3:0] dq, input [3:0] fpga_oe);
    reg [7:0] mem [0:65535];
    integer i;
    initial for (i = 0; i < 65536; i = i + 1) mem[i] = (i * 7 + 3) ^ (i >> 8);
    reg [7:0] sr;
    initial sr = QE ? 8'h40 : 8'h00;
    reg [7:0] cmd;
    integer nedge;
    reg [23:0] addr;
    reg [3:0] out;
    reg [3:0] oen;
    assign dq[0] = oen[0] ? out[0] : 1'bz;
    assign dq[1] = oen[1] ? out[1] : 1'bz;
    assign dq[2] = oen[2] ? out[2] : 1'bz;
    assign dq[3] = oen[3] ? out[3] : 1'bz;
    integer cmd_count [0:255];
    integer writes_executed, hold_low, wp_low, contention, quad_without_qe;
    integer wip_left;
    reg rsten;
    initial begin
        for (i = 0; i < 256; i = i + 1) cmd_count[i] = 0;
        writes_executed = 0; hold_low = 0; wp_low = 0; contention = 0;
        quad_without_qe = 0; oen = 0; nedge = 0; rsten = 0; wip_left = WIP_READS;
        if (WIP_READS > 0) sr = sr | 8'h01;
    end
    always @(negedge cs_n) begin nedge = 0; cmd = 0; end
    always @(posedge cs_n) begin
        oen <= #(TV) 4'b0000;
        if (nedge >= 8 && nedge % 8 == 0 &&
            (cmd == 8'h06 || cmd == 8'h02 || cmd == 8'h38 || cmd == 8'h20 ||
             cmd == 8'h52 || cmd == 8'hD8 || cmd == 8'h60 || cmd == 8'hC7 ||
             cmd == 8'h01 || cmd == 8'h2F || cmd == 8'h35 || cmd == 8'hB1 ||
             cmd == 8'hB9 || cmd == 8'h99)) begin
            writes_executed = writes_executed + 1;
            $display("FLASH: write-type command %02x executed", cmd);
        end
        if (nedge == 8 && cmd == 8'h66) rsten = 1; else if (nedge >= 8) rsten = 0;
        // RDSR is 8 + 7 rising edges: none follows the last bit.
        if (nedge >= 15 && cmd == 8'h05 && wip_left > 0) begin
            wip_left = wip_left - 1;
            if (wip_left == 0) sr = sr & 8'hFE;
        end
    end
    always @(posedge sck) if (!cs_n) begin
        if (!QE && dq[3] !== 1'b1) hold_low = hold_low + 1;
        if (!QE && dq[2] !== 1'b1) wp_low = wp_low + 1;
        if (nedge < 8) cmd = {cmd[6:0], dq[0] === 1'b1};
        else if (nedge < 32) addr = {addr[22:0], dq[0] === 1'b1};
        nedge = nedge + 1;
        if (nedge == 8) cmd_count[cmd] = cmd_count[cmd] + 1;
        if (nedge == 8 && cmd == 8'h6B && !QE) quad_without_qe = quad_without_qe + 1;
    end
    reg [7:0] b;
    integer k;
    always @(negedge sck) if (!cs_n && nedge >= 8) begin
        if (cmd == 8'h05) begin
            out <= #(THO) 4'bxxxx;
            out <= #(TV) {2'b00, sr[7 - (nedge - 8) % 8], 1'b0};
            oen <= #(TV) 4'b0010;
        end else if (cmd == 8'h03 && nedge >= 32) begin
            b = mem[(addr + (nedge - 32) / 8) & 16'hFFFF];
            out <= #(THO) 4'bxxxx;
            out <= #(TV) {2'b00, b[7 - (nedge - 32) % 8], 1'b0};
            oen <= #(TV) 4'b0010;
        end else if (cmd == 8'h6B && nedge >= 40 && QE) begin
            k = nedge - 40;
            b = mem[(addr + k / 2) & 16'hFFFF];
            out <= #(THO) 4'bxxxx;
            out <= #(TV) (k % 2 == 0) ? b[7:4] : b[3:0];
            oen <= #(TV) 4'b1111;
        end
    end
    // The model and the FPGA never drive the same line at once.
    always #0.5 if ((oen & fpga_oe) != 0) contention = contention + 1;
endmodule
"""

EXPECTED_BYTE = "(i * 7 + 3) ^ (i >> 8)"


def expected_byte(addr: int) -> int:
    i = addr & 0xFFFF
    return ((i * 7 + 3) ^ (i >> 8)) & 0xFF
