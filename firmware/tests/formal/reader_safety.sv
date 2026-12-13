// Safety properties of SpiFlashReaderCore + SpiFlashGuard (core_top, made
// from Migen by tests/unit/flash_rtl.py), checked at the pads.
//
// Every input is free on every cycle: the request (start, addr, length), the
// consumer's room, reset, and whatever the flash drives back on DQ0..DQ3
// (so also every status register value). The monitor rebuilds what the
// flash sees -- rising SCK edges while CS# is low, the first eight DQ0 bits
// of each transaction -- and asserts:
//
//   cmd_ok      every command byte that completes is 66, 05, 03 or 6B:
//               no write enable, program, erase, WRSR, WRSCUR, nothing else
//   not_blocked the guard never has to refuse anything
//   edge_ok     no rising SCK edge in a cycle where CS# changes, and DQ0 is
//               driven and stable across every command/address edge
//   io23_high   IO2 (WP#) and IO3 (HOLD#) are never driven low
//   io23_quad   they are released only inside a 6B transaction after its
//               address (or the cycle after its CS# rises), only in quad
//               mode, and quad mode means the status read had QE = 1 and
//               WIP = 0
//   no_fight    the FPGA never drives SO after a command byte, nor any line
//               in a 6B data phase
//
// SPDX-License-Identifier: MIT
module reader_safety (
    input        clk,
    input        rst,
    input        start,
    input [23:0] addr,
    input [23:0] length,
    input        room,
    input [3:0]  pad_dq_i
);
    wire       idle, data_valid, blocked, pad_cs_n, pad_sck;
    wire [7:0] data, status;
    wire [1:0] mode;
    wire [3:0] pad_dq_o, pad_dq_oe;

    core_top dut (
        .sys_clk(clk), .sys_rst(rst),
        .start(start), .addr(addr), .length(length), .idle(idle),
        .room(room), .data(data), .data_valid(data_valid),
        .mode(mode), .status(status), .blocked(blocked),
        .pad_cs_n(pad_cs_n), .pad_sck(pad_sck), .pad_dq_o(pad_dq_o),
        .pad_dq_oe(pad_dq_oe), .pad_dq_i(pad_dq_i)
    );

    reg       init = 1;
    reg       past_cs_n = 1, past_sck = 0, past_dq0 = 0, past_qwin = 0;
    reg [5:0] edges = 0;   // rising edges in this transaction (saturates)
    reg [7:0] cmd = 0;     // the command byte so far

    wire rise = pad_sck && !past_sck && !pad_cs_n && !past_cs_n;
    wire [7:0] cmd_next = {cmd[6:0], pad_dq_o[0]};
    wire qwin = !pad_cs_n && cmd == 8'h6B && edges >= 32;

    always @(posedge clk) begin
        init <= 0;
        past_cs_n <= pad_cs_n;
        past_sck <= pad_sck;
        past_dq0 <= pad_dq_o[0];
        past_qwin <= qwin;
        if (pad_cs_n) begin
            edges <= 0;
            cmd <= 0;
        end else if (rise) begin
            if (edges != 6'd63) edges <= edges + 1;
            if (edges < 8) cmd <= cmd_next;
        end
    end

    // The first cycle is a reset (the converted top's output registers have
    // no initial values; inside the SoC they start at their reset values).
    // After that, rst is free like every other input.
    always @(*) if (init) assume (rst);

    always @(*) if (!init) begin
        // cmd_ok
        if (rise && edges == 7)
            assert (cmd_next == 8'h66 || cmd_next == 8'h05 ||
                    cmd_next == 8'h03 || cmd_next == 8'h6B);
        // not_blocked
        assert (!blocked);
        // edge_ok
        assert (!(pad_cs_n != past_cs_n && pad_sck && !past_sck));
        if (rise && edges < 32) assert (pad_dq_oe[0] && pad_dq_o[0] == past_dq0);
        // io23_high
        assert (!pad_dq_oe[2] || pad_dq_o[2]);
        assert (!pad_dq_oe[3] || pad_dq_o[3]);
        // io23_quad
        if (!pad_dq_oe[2] || !pad_dq_oe[3]) assert ((qwin || past_qwin) && mode == 2);
        if (rise && edges == 7 && cmd_next == 8'h6B) assert (mode == 2);
        if (mode == 2) assert (status[6] && !status[0]);
        // no_fight
        if (!pad_cs_n && edges >= 8) assert (!pad_dq_oe[1]);
        if (!pad_cs_n && cmd == 8'h6B && edges >= 40) assert (pad_dq_oe == 4'b0000);
    end
endmodule
