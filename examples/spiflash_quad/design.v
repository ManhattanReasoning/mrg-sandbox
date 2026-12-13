// Stream the board's SPI flash through the platform's read engine
// (spiflash_rd_* ports): quad reads (0x6B) when the flash's QE bit is set,
// single-line reads (0x03) otherwise. The engine picks the mode itself and
// reports it in spiflash_rd_mode; this design never sees the flash pins and
// never chooses a command (firmware/HARDWARE.md, "SPI flash").
//
// Registers (32-bit word address on wb_adr):
//   0  W  start: read LEN bytes at ADDR. [0] sink: 1 = only count and
//         checksum the bytes (full speed), 0 = also keep them for reg 7.
//         Ignored while a read is running.
//      R  [1:0] mode (0 probing, 1 single 0x03, 2 quad 0x6B), [2] ready,
//         [3] running, [15:8] the flash status register the engine read
//   1  RW ADDR [23:0]
//   2  RW LEN [23:0] (bytes, 1..16M-1)
//   3  R  clock cycles from the start to the last byte
//   4  R  bytes received
//   5  R  sum of the bytes, mod 2^32
//   6  R  checksum: c = {c[30:0], c[31]} ^ byte, for each byte in order
//   7  R  keep mode: the next four bytes, first in [7:0] (pops them; read
//         reg 8 first, a pop with nothing kept returns stale data)
//   8  R  words ready to pop at reg 7 (a partial last word counts once the
//         read has finished)
//
// In keep mode the design holds up to 255 words and stops taking bytes
// (spiflash_rd_ack low) when that is full: the engine then pauses the flash
// clock, so nothing is lost however slowly the words are popped.
//
// SPDX-License-Identifier: MIT
module spiflash_quad (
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

    output reg         spiflash_rd_start,
    output reg  [23:0] spiflash_rd_addr,
    output reg  [23:0] spiflash_rd_len,
    input  wire        spiflash_rd_ready,
    input  wire [7:0]  spiflash_rd_data,
    input  wire        spiflash_rd_valid,
    output wire        spiflash_rd_ack,
    input  wire [1:0]  spiflash_rd_mode,
    input  wire [7:0]  spiflash_rd_status
);
    reg         sink, running;
    reg  [31:0] cycles, nbytes, sum, chk;

    // Keep buffer: 256 words, bytes packed little-endian.
    reg  [31:0] buffer [0:255];
    reg  [7:0]  wr_ptr, rd_ptr;
    reg  [31:0] pack;
    reg  [1:0]  lane;
    wire [7:0]  used = wr_ptr - rd_ptr;
    wire        full = used >= 8'd254;

    assign spiflash_rd_ack = running && (sink || !full);
    wire take = spiflash_rd_valid && spiflash_rd_ack;
    wire [31:0] nbytes_next = nbytes + 1;

    wire access = wb_cyc && wb_stb && !wb_ack;
    wire start = access && wb_we && wb_adr == 0 && !running && spiflash_rd_ready;
    wire pop = access && !wb_we && wb_adr == 7;

    always @(posedge clk) begin
        wb_ack <= access;
        spiflash_rd_start <= 0;
        if (access && wb_we && wb_adr == 1) spiflash_rd_addr <= wb_dat_w[23:0];
        if (access && wb_we && wb_adr == 2) spiflash_rd_len <= wb_dat_w[23:0];
        case (wb_adr)
            0: wb_dat_r <= {16'b0, spiflash_rd_status, 4'b0, running,
                            spiflash_rd_ready, spiflash_rd_mode};
            1: wb_dat_r <= {8'b0, spiflash_rd_addr};
            2: wb_dat_r <= {8'b0, spiflash_rd_len};
            3: wb_dat_r <= cycles;
            4: wb_dat_r <= nbytes;
            5: wb_dat_r <= sum;
            6: wb_dat_r <= chk;
            7: wb_dat_r <= buffer[rd_ptr];
            8: wb_dat_r <= {24'b0, used};
            default: wb_dat_r <= 32'b0;
        endcase
        if (pop && used != 0) rd_ptr <= rd_ptr + 1;

        if (rst) begin
            running <= 0;
            wr_ptr <= 0;
            rd_ptr <= 0;
        end else if (start) begin
            spiflash_rd_start <= 1;
            running <= 1;
            sink <= wb_dat_w[0];
            cycles <= 0;
            nbytes <= 0;
            sum <= 0;
            chk <= 0;
            lane <= 0;
            pack <= 0;
        end else if (running) begin
            cycles <= cycles + 1;
            if (take) begin
                nbytes <= nbytes_next;
                sum <= sum + spiflash_rd_data;
                chk <= {chk[30:0], chk[31]} ^ spiflash_rd_data;
                if (!sink) begin
                    pack[8 * lane +: 8] <= spiflash_rd_data;
                    lane <= lane + 1;
                    if (lane == 3 || nbytes_next[23:0] == spiflash_rd_len) begin
                        buffer[wr_ptr] <= lane == 0 ? {24'b0, spiflash_rd_data}
                                        : lane == 1 ? {16'b0, spiflash_rd_data, pack[7:0]}
                                        : lane == 2 ? {8'b0, spiflash_rd_data, pack[15:0]}
                                        : {spiflash_rd_data, pack[23:0]};
                        wr_ptr <= wr_ptr + 1;
                        lane <= 0;
                        pack <= 0;
                    end
                end
                if (nbytes_next[23:0] == spiflash_rd_len) running <= 0;
            end
        end
    end
endmodule
