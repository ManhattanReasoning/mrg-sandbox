// Read the board's SPI flash from a user design (spiflash_* ports).
//
// A minimal single-line SPI master behind the Wishbone contract, mode 0,
// SCK = clk / 4. The platform's guard sits between the spiflash_* ports and
// the flash and only lets read commands through (firmware/HARDWARE.md, "SPI
// flash"); this design never sees the pins.
//
// Registers (32-bit word address on wb_adr):
//   0  W  start: [7:0] command byte, [8] send the 24-bit address in reg 1
//         after it, [11:9] bytes to read (0..4). Writing while busy is ignored.
//      R  status: [0] busy, [1] the guard refused the last command
//   1  RW address [23:0]
//   2  R  data: the bytes read, first byte in [7:0]
//
// Example: write 0x0000069F to reg 0 (RDID, 3 bytes) -> reg 2 = 0x001820C2.
//          write 0x00000903 to reg 0 with reg 1 = A (READ, 4 bytes at A).
//
// Timing: the guard registers the outputs and spiflash_dq_i once each, so
// the bit the flash shifts out after the falling SCK this design's register
// drives at edge E reaches spiflash_dq_i at edge E + 2 or E + 3 (E + 2 when
// the flash's clock-to-output delay plus I/O delays fit in one clock
// period). The design samples it at E + 4, the edge where it drives the
// next falling SCK.
//
// SPDX-License-Identifier: MIT
module spiflash_read (
    input  wire        clk,
    input  wire        rst,
    input  wire        wb_cyc,
    input  wire        wb_stb,
    input  wire        wb_we,
    input  wire [8:0]  wb_adr,
    input  wire [31:0] wb_dat_w,
    input  wire [3:0]  wb_sel,
    output reg  [31:0] wb_dat_r,
    output reg         wb_ack,

    output reg         spiflash_cs_n,
    output reg         spiflash_sck,
    output wire [3:0]  spiflash_dq_o,
    output wire [3:0]  spiflash_dq_oe,
    input  wire [3:0]  spiflash_dq_i,
    input  wire        spiflash_blocked
);
    reg  [23:0] addr;
    reg  [31:0] data;
    reg  [31:0] tx;          // bits still to send, MSB first
    reg  [5:0]  tx_bits;     // how many of them
    reg  [5:0]  rx_bits;     // bits still to receive
    reg  [1:0]  phase;       // SCK quarter: 0,1 low; 2,3 high
    reg         busy, refused;
    reg         mosi;

    assign spiflash_dq_o  = {3'b111, mosi};   // WP# and HOLD# high
    assign spiflash_dq_oe = 4'b1101;          // DQ1 (SO) is the input

    // Received bit number counted from the first one: byte rx_index, bit
    // within the byte bit_index (0 = MSB).
    reg  [5:0]  total_rx;
    wire [5:0]  rx_done = total_rx - rx_bits;
    wire [1:0]  rx_index = rx_done[4:3];
    wire [2:0]  bit_index = rx_done[2:0];

    wire start = wb_cyc && wb_stb && !wb_ack && wb_we && wb_adr == 0 && !busy;

    always @(posedge clk) begin
        wb_ack <= wb_cyc && wb_stb && !wb_ack;
        if (wb_cyc && wb_stb && !wb_ack && wb_we && wb_adr == 1)
            addr <= wb_dat_w[23:0];
        case (wb_adr)
            0: wb_dat_r <= {30'b0, refused, busy};
            1: wb_dat_r <= {8'b0, addr};
            2: wb_dat_r <= data;
            default: wb_dat_r <= 32'b0;
        endcase

        if (rst) begin
            busy <= 0;
            spiflash_cs_n <= 1;
            spiflash_sck <= 0;
            refused <= 0;
        end else if (start) begin
            busy <= 1;
            refused <= 0;
            data <= 0;
            tx <= wb_dat_w[8] ? {wb_dat_w[7:0], addr} : {wb_dat_w[7:0], 24'b0};
            tx_bits <= wb_dat_w[8] ? 32 : 8;
            rx_bits <= {wb_dat_w[11:9], 3'b000};
            phase <= 0;
            mosi <= wb_dat_w[7];
            spiflash_cs_n <= 0;
        end else if (busy) begin
            if (spiflash_blocked)
                refused <= 1;
            phase <= phase + 1;
            case (phase)
                0: ;
                1: spiflash_sck <= 1;              // flash latches MOSI
                2: ;
                3: begin                           // falling edge
                    spiflash_sck <= 0;
                    if (tx_bits != 0) begin
                        tx <= {tx[30:0], 1'b0};
                        tx_bits <= tx_bits - 1;
                        mosi <= tx[30];
                    end else if (rx_bits != 0) begin
                        rx_bits <= rx_bits - 1;
                    end
                    if (tx_bits == 0 && rx_bits != 0) begin
                        // First byte into [7:0], MSB first within a byte.
                        data <= data | (spiflash_dq_i[1] << {rx_index, ~bit_index});
                    end
                    if ((tx_bits == 1 && rx_bits == 0) || (tx_bits == 0 && rx_bits == 1)
                        || spiflash_blocked) begin
                        busy <= 0;
                        spiflash_cs_n <= 1;
                    end
                end
            endcase
        end
    end

    always @(posedge clk) if (start) total_rx <= {wb_dat_w[11:9], 3'b000};
endmodule
