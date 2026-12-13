# Hardware bring-up (single node)

Hardware-verified knowledge ported from the ecp5-ethernet-soc prototype.
Applies to one ECP5 evaluation board + LAN8720 PHY; the 10-node cluster
automates the host side of this via infra/ and scripts/.

## Parts

| Item | Part |
|------|------|
| FPGA board | Lattice ECP5 Evaluation Board (LFE5UM5G-85F-8BG381) |
| Ethernet PHY | Waveshare LAN8720 ETH Board (HW-156) |
| Host Ethernet | USB-to-Ethernet adapter (interface name varies; `ifconfig -l`) |
| Programming | Mini USB cable to the board's FTDI port |

The mini USB cable must stay connected during operation: the board's
12 MHz oscillator (ball A10) is sourced from the FTDI chip and is only
present while USB is connected.

## LAN8720 to J40 wiring

| LAN8720 label | ECP5 ball | Signal | Direction |
|---------------|-----------|--------|-----------|
| nINT/RETCLK | J4 | REFCLK | Input to FPGA (PHY drives 50 MHz) |
| TX0 | K2 | TXD0 | Output from FPGA |
| TX1 | M5 | TXD1 | Output from FPGA |
| TX_EN | J5 | TXEN | Output from FPGA |
| RX0 | G1 | RXD0 | Input to FPGA |
| RX1 | N5 | RXD1 | Input to FPGA |
| CRS | L5 | CRS_DV | Input to FPGA |
| MDIO | L4 | MDIO | Bidirectional (1.5 kOhm pull-up on breakout) |
| MDC | K4 | MDC | Output from FPGA |
| GND | J40 pin 19 | GND | |
| VCC | J40 pin 20 | 3.3V (EXPCON_3V3) | |

nRST is not exposed on the LAN8720 header -- pulled high internally.
Pin constraints live in `src/cloud_fpga_firmware/platform.py` (`_io`);
there is no separate `.lpf` file.

## User GPIO (Versa header J39)

A user design can drive and read the 20 signal pins of the fitted 2x20
header J39 through optional `gpio_i` / `gpio_o` / `gpio_oe` ports (contract
and pin map: `src/cloud_fpga_firmware/gpio.py`). Source: Lattice
FPGA-EB-02017-1.3, Table 5.1 and the schematic; banks from the Trellis
database. J39 pin 29 is E7 per the schematic (the table leaves it blank).

| GPIO bit | J39 pin | Ball | Bank | Signal level |
|---|---|---|---|---|
| 0 | 4 | D15 | 1 | 2.5 V |
| 1 | 5 | B15 | 1 | 2.5 V |
| 2 | 6 | C15 | 1 | 2.5 V |
| 3 | 7 | B13 | 1 | 2.5 V |
| 4 | 8 | B20 | 1 | 2.5 V |
| 5 | 9 | D11 | 1 | 2.5 V |
| 6 | 10 | E11 | 1 | 2.5 V |
| 7 | 11 | B12 | 1 | 2.5 V |
| 8 | 12 | C12 | 1 | 2.5 V |
| 9 | 13 | D12 | 1 | 2.5 V |
| 10 | 14 | E12 | 1 | 2.5 V |
| 11 | 15 | C13 | 1 | 2.5 V |
| 12 | 16 | D13 | 1 | 2.5 V |
| 13 | 17 | E13 | 1 | 2.5 V |
| 14 | 18 | A14 | 1 | 2.5 V |
| 15 | 19 | A9 | 0 | 3.3 V |
| 16 | 20 | B10 | 0 | 3.3 V |
| 17 | 29 | E7 | 0 | 3.3 V |
| 18 | 31 | A11 | 0 | 3.3 V |
| 19 | 33 | A19 | 1 | 2.5 V |

J39 power pins: 3/23 2.5 V, 21 5 V, 25/27 and 35/37/39 3.3 V; 2 NC; the
rest GND. Bank 1 (VCCIO1) is 2.5 V by default (resistors), bank 0 (VCCIO0)
3.3 V (jumper JP10). Bank 1 pins are LVCMOS25: they output 2.5 V. A 3.3 V
peripheral's open-drain lines pulled up to 3.3 V (I2C) are within the
ECP5's LVCMOS25 input rating (VIH max 3.6 V), but a 2.5 V high may be too
low for a 3.3 V input: use the bank 0 pins for 3.3 V push-pull signals.

Lab wiring (2026-12-01): board 4 has a GY-521 (MPU-6050) on J39, SCL on
pin 17 (E13), SDA on pin 16 (D13), address 0x68. On boards 1, 2, 3 and 5
all 20 J39 pins float (each follows the FPGA's internal pull-up and
pull-down).

Not exposed: J40 (the LAN8720 wiring above plus the rest of that header),
the Raspberry Pi socket JP8 (shares four pins with JTAG through R38-R41),
the PMOD header J31 (not fitted, BOM item 54).

## SPI flash (read-only, `spiflash_*` or `spiflash_rd_*` ports)

The board's SPI configuration flash (Macronix MX25L12835F family, JEDEC id
C2 20 18, 16 MB, bank 8 at 3.3 V) is free for user data: boards are
configured over JTAG and never boot from it. Its contents outlive the
design that wrote them and are shared by everyone who uses the board, so a
user design can only **read** it. Contract: `src/cloud_fpga_firmware/spiflash.py`;
gateware: `flashguard.py`; example: `examples/spiflash_read/design.v`.

| Flash signal | Ball | How the SoC drives it |
|---|---|---|
| SCK | MCLK (dedicated configuration pin) | `USRMCLK` primitive, owned by the SoC |
| CS# | R2 | output from the guard |
| DQ0 / SI | W2 | bidirectional, guard-controlled |
| DQ1 / SO | V2 | bidirectional, guard-controlled |
| DQ2 / WP# | Y2 | bidirectional, guard-controlled |
| DQ3 / HOLD# | W1 | bidirectional, guard-controlled |

All five balls are LVCMOS33 with the FPGA pull-up on. A design opts in with
these top-level ports, all in the user clock domain:

```verilog
output       spiflash_cs_n,     // chip select, active low
output       spiflash_sck,      // serial clock (SPI mode 0 or 3)
output [3:0] spiflash_dq_o,     // DQ0..DQ3 to drive
output [3:0] spiflash_dq_oe,    // 1 = drive DQn
input  [3:0] spiflash_dq_i,     // DQ0..DQ3 as seen on the pads
input        spiflash_blocked   // optional: the guard refused the command
```

Between those ports and the pads sits `SpiFlashGuard`, which the design
cannot bypass:

- It watches the first eight rising SCK edges of every transaction (the
  command byte, on DQ0). During them it drives DQ0 itself from
  `spiflash_dq_o[0]`, keeps DQ0 steady across each edge, and drives DQ1..DQ3
  high, so the flash sees exactly the byte the guard sees.
- Only these commands get their eighth edge: 03 READ, 0B FAST_READ,
  3B DREAD, 6B QREAD, BB 2READ, EB 4READ, 9F RDID, 05 RDSR, 5A RDSFDP,
  AB RES, 66 RSTEN, 99 RST. For any other byte the guard raises CS# instead;
  the flash discards the seven bits it got. CS# stays high and
  `spiflash_blocked` stays 1 until the design raises `spiflash_cs_n`.
  (Plain 03 READ has a lower maximum SCK than the fast reads on this flash
  family; use 0B or a dual/quad read at high SCK rates.)
- After an allowed command the design drives every line as it likes until
  it raises CS#. Writes are impossible: every program, erase or register
  write needs write-enable (06) first, and 06 never gets through.
- SCK does not change in the same cycle as CS#.

Not available: 0x35 (on this part it enters QPI mode, where commands use
four lines) and continuous-read/XIP mode (a transaction must start with a
command). The quad reads 6B/EB need the flash's non-volatile QE bit, which
users cannot set (that is a status write): the platform sets it on every
board, and `RDSR` (05) tells a design whether it is set.

Timing: the guard registers the outputs and `spiflash_dq_i` once each. The
pads follow the design's outputs one clock later; `spiflash_dq_i` shows the
pads one clock later again. Say the design's `spiflash_sck` register goes
low at clock edge E: the pad falls at E + 1, the flash puts out its next bit
within its clock-to-output delay (8 ns max), and the guard's input register
takes it at E + 2 if that delay plus the I/O delays fit in one user clock
period, else at E + 3. So a design register that samples `spiflash_dq_i` at
edge E + 3 gets the bit when the period allows it, and one that samples at
E + 4 gets it in any case; the example design does the latter, with SCK =
clock / 4. SCK can be at most the user clock / 2. (Simulated, see
`tests/unit/test_spiflash_example.py`; not yet measured on hardware.)

### The read engine (`spiflash_rd_*` ports): quad reads

Instead of the pins, a design can take a byte stream from the platform's
read engine (`src/cloud_fpga_firmware/flashreader.py`; example:
`examples/spiflash_quad/design.v`). The engine issues every flash command
itself, so a design never chooses one:

```verilog
output        spiflash_rd_start,   // request a read (taken while rd_ready)
output [23:0] spiflash_rd_addr,    // first byte, sampled with start
output [23:0] spiflash_rd_len,     // bytes (0 = none), sampled with start
input         spiflash_rd_ready,   // probed, and no read in flight
input  [7:0]  spiflash_rd_data,    // next byte, while rd_valid
input         spiflash_rd_valid,
output        spiflash_rd_ack,     // pop it; hold low to pause the stream
input  [1:0]  spiflash_rd_mode,    // optional: 0 probing, 1 single, 2 quad
input  [7:0]  spiflash_rd_status   // optional: status register read at start
```

A design has these or the pin-level ports, not both. What the engine does:

- At start-up it sends RSTEN (0x66, never followed by RST: it only takes a
  flash out of continuous-read mode an earlier design may have left it in),
  then reads the status register (RDSR 0x05). If QE (bit 6) is set it uses
  **QREAD 0x6B** (1-1-4: command and address on DQ0, 8 dummy clocks, data
  on DQ0..DQ3) for every read; if not, **READ 0x03** (single line, what
  designs used before). `spiflash_rd_mode` says which. The platform sets QE
  on every board; a design can never write any flash register.
- 0x6B rather than 0xEB (1-4-4): the address goes out on DQ0 too, so the
  guard's command parser stays exact and IO2/IO3 never carry anything from
  the FPGA; 0x6B has no mode byte, so the flash can never be left in
  continuous-read mode (where it would take the next command, ours or the
  host's, as an address); and its 8 dummy clocks are fixed, while 0xEB's
  depend on the configuration register. It costs 20 more clocks per read
  request (40 before the first data instead of 20): nothing for streams.
- WP#/IO2 and HOLD#/IO3 are driven high at all times, except inside a 0x6B
  transaction from the end of its address until CS# rises, when they are
  released for the flash to drive. Their output value is a constant 1, and
  with QE = 0 the engine never releases them: it is safe whatever QE is.
- The engine and its own `SpiFlashGuard` run in the fixed 50 MHz control
  clock (cd_sys), not the user clock, so its SCK (25 MHz) and its sampling
  point are the same in every build and every clock variant. Requests cross
  to it through a toggle handshake, the data back through an asynchronous
  FIFO; when a design holds `spiflash_rd_ack` low the engine stops SCK
  between bytes, so nothing is lost.
- Measured on the board (examples/spiflash_quad, 1 MiB streams): **12.50
  MB/s with QE = 1 and 3.125 MB/s with QE = 0**, both the theoretical rate
  at SCK = 25 MHz (simulation: 12.46 and 3.12 MB/s at the PLL's real cd_sys).
  1 MiB read back byte for byte in quad mode, through back-pressure.

Proved, not just tested: `tests/formal/reader_safety.sv` (SymbiYosys, IC3,
all input sequences: requests, back-pressure, reset and every value the
flash can send back) shows at the pads that every command the engine plus
guard ever completes is 66, 05, 03 or 6B, that the guard never has to
refuse one, that IO2/IO3 are never driven low and are released only inside
a 6B transaction in quad mode after a status read with QE = 1, and that the
FPGA never drives a line the flash is driving. A mutant engine that sends
0x02 fails the proof. `tests/unit/test_flashreader.py` simulates it against
a flash model with QE = 0 and QE = 1.

The build refuses, in both export paths and again in the SoC stage, any
design that instantiates `USRMCLK`, an I/O buffer (`TRELLIS_IO`, `BB`, `OB`,
...), I/O logic, JTAG, SerDes or global set/reset primitives, or carries a
`LOC` attribute: user designs reach pins only through their contract ports
(`src/cloud_fpga_firmware/primitives.py` has the allowlist). For bitstreams
not built by this pipeline, `python -m cloud_fpga_firmware.flashcheck
BITSTREAM` reports whether the bitstream drives the flash clock (USRMCLK) at
all; without it the flash cannot receive any command.

## Platforms and transport (`MRG_PLATFORM`)

The board's control plane is built one of two ways; the user-design contract
(Wishbone at `USER_BASE`, `gpio_*`, `spiflash_*`), the identity ROM and its
flash-time patch, and the bitstream file name are the same on both.

| | `etherbone` (default) | `cpu` (`MRG_PLATFORM=cpu`) |
|---|---|---|
| Control plane | LiteEth hardware UDP/IP, no CPU (`eb_soc.py`) | VexRiscv + lwIP firmware (`sw/`) |
| Transport | Etherbone over UDP port 1234 (firmware/ETHERBONE.md) | Wishbone-over-TCP bridge, TCP port 1234 (protocol v2, firmware/README.md) |
| ICMP / ARP | LiteEth | lwIP |
| PHY bring-up | gateware FSM (`mdio.py`) | firmware, over LiteEth's MDIO CSRs |

`MRG_PLATFORM` unset or empty means `etherbone`; any value other than
`etherbone` or `cpu` fails the build before its first stage. The CPU
platform stays buildable for designs and tools that need it.

A host that drives both tells them apart after each flash by probing (an
Etherbone probe on UDP 1234 and a TCP connect on 1234; neither stack answers
the other). A host agent with Etherbone support translates protocol v2 into
Etherbone, so clients above it see the same ops and replies either way.

## Network addresses

| Device | IP | MAC |
|--------|----|----|
| Host-side interface | 192.168.1.1 (dev) / 192.168.1.10 (cluster, see infra/netplan) | OS-assigned |
| FPGA board n | 192.168.1.(101 + n) | `02:00:00:00:00:(01 + n)` (hex) |

FPGA MACs are locally-administered unicast (`02:` prefix). Never reuse
the host adapter's MAC for an FPGA: the OS silently discards ARP replies
that appear to come from its own MAC.

A board's address is not compiled in: it is patched into the bitstream at
flash time from the board's id (next section).

## Board identity

Every SoC bitstream is board-independent. The board's network identity lives
in its own small read-only memory, patched in by the lab host when it flashes
a board, so a build never needs to know which board it will land on.

**Identity ROM.** 512 x 32-bit words at `IDENTITY_BASE = 0xA0000000`
(`IDENTITY_SIZE = 0x800`, uncached, read-only; `memmap.py`, LiteX
`wishbone.SRAM(read_only=True)`). It maps to exactly one DP16KD in 512x36
mode (about +78 LUTs, +2 FFs; no timing impact). LiteX emits
`IDENTITY_BASE`/`IDENTITY_SIZE` in `generated/mem.h` and
`gateware/cloud_fpga_soc_identity.init`.

**Placeholder.** Every build initialises the ROM with
`src/cloud_fpga_firmware/identity_placeholder.hex`: 512 random words,
generated once with `ecpbram -g identity_placeholder.hex -w 32 -d 512 -s
1296191305`, sha256
`e54a7cffc8d2a54a770774b89a03d968002ca0e68c7a33223a90e2660201a54d`. All 32
bit-columns are distinct, which is what lets `ecpbram` find this one BRAM in
a packed bitstream. **It is fixed forever**: the lab host pins the same bytes
by sha256, so changing it breaks flashing.

**Identity image** (`identity_<id>.hex`, 512 lines of 8 hex digits; word n is
the 32-bit value at `IDENTITY_BASE + 4n`):

| Word | Value | Example, id 0 |
|------|-------|---------------|
| 0 | magic `0x4D524749` ("MRGI") | `4d524749` |
| 1 | version, `1` | `00000001` |
| 2 | board id | `00000000` |
| 3 | IPv4, big-endian: `0xC0A80100 \| (101 + id)` | `c0a80165` |
| 4 | MAC bytes 0..1 in the low 16 bits; high 16 bits must be 0 | `00000200` |
| 5 | MAC bytes 2..5, big-endian | `00000001` |
| 6 | check: `~(w0 ^ w1 ^ w2 ^ w3 ^ w4 ^ w5)` | `7205bbd3` |
| 7..511 | `~placeholder[n]` (bitwise NOT of the placeholder word) | |

The NOT-placeholder padding is required, not cosmetic: it keeps every
bit-column of the image unique, so the identity can be located again to
verify a patched bitstream, and no part of the image equals the placeholder.
With zero padding `ecpbram` fails ("Conflicting from pattern for bit slice").
Ids run 0..153 (the last address the formula gives is 192.168.1.254).

**Firmware.** `sw/identity.h` reads words 0..6 at boot and checks the magic,
version, check word and the MAC high half. On failure (e.g. an unpatched
placeholder bitstream) the firmware halts before `lwip_init` with debug LEDs
`0x0A` (D7 + D9) and never joins the network, so an unpatched bitstream cannot
claim any board's address. Otherwise it uses the decoded MAC and IP.

**Gateware (Etherbone platform).** `identity_rom.py` applies the same checks
in a boot loader before the PHY's receive stream is opened. A placeholder or
bad image lights D8 and the board sends nothing (no ARP, no reply); a valid
one lights D6 and its MAC and IP feed LiteEth's UDP/IP core.

**Flash-time patch.** `python -m cloud_fpga_firmware.identity patch in.bit
<id> -o out.bit` (or `identity.patch_bitstream()`; stdlib only, needs
prjtrellis' `ecpunpack`, `ecpbram`, `ecppack`):

1. `ecpunpack in.bit in.config`. Always unpack the bitstream itself; the
   LiteX-written `gateware/*.config` is not byte-identical.
2. `ecpbram -i in.config -o out.config -f identity_placeholder.hex -t
   identity_<id>.hex`.
3. Compare the configs. `ecpbram` exits 0 and changes nothing when the
   placeholder is absent, so its exit code proves nothing. Refuse (exit 2)
   when nothing changed, or when the changes are not confined to a single
   `.bram_init` block (a user design that embeds the placeholder words too).
4. `ecppack --bootaddr 0 --compress out.config out.bit` (LiteX's flags).
5. Verify: re-unpack `out.bit`, which must equal `out.config`; swapping the
   identity back to the placeholder must reproduce `in.config` exactly.

`python -m cloud_fpga_firmware.identity hex <id>` prints the identity image.
A patch of a full SoC bitstream takes about 12 s natively on an
Apple-silicon Mac; each tool run is capped at 600 s and a timeout is a
refusal. Keep the pristine upload and always patch from it: a patched
bitstream no longer contains the placeholder, so patching it again is
refused (and `patch_bitstream` refuses to overwrite its own input). The
output is written atomically. `firmware/build.py --fpga-id N` runs the same patch for
manual bring-up.

**What the placeholder check does and does not prove.** It stops cloud-build
mistakes and naive address spoofing: a bitstream without the identity ROM
cannot be flashed. It does not stop a determined local uploader, who controls
the whole bitstream and could include a placeholder BRAM while running
firmware that ignores it. A host that needs that guarantee should also check,
after flashing, that the board answers only at its expected IP and MAC.

**Compatibility and rollout order.** Bitstreams built before the identity ROM
(firmware compiled with `-DFPGA_ID=<slot>`, e.g. the committed `base.bit`, or
any build from an image that predates this change) contain no placeholder, so
the patch refuses them with "placeholder not found"; they still answer at
their compiled slot address. Conversely, a bitstream built with the identity
ROM and flashed *without* the patch never joins the network (LED `0x0A`). So:

1. The lab host must patch at flash time before any build image with the
   identity ROM is used, i.e. before the cloud build image's `SANDBOX_TAG`
   (and `mrg-local-build`, which derives from it) moves to such an image.
2. While older bitstreams may still arrive (in-flight jobs, users with an
   older local build image), the host should treat "placeholder not found"
   on an upload as a legacy bitstream and flash it unpatched at its build
   slot's address, rather than failing the job. That fallback trusts the
   compiled address, so the anti-spoofing check only holds once it is
   removed; remove it when legacy builds have drained.

## Toolchain install

```sh
conda create -n litex-ecp5 python=3.11 && conda activate litex-ecp5

# LiteX MUST come from git -- the PyPI release is broken on Python 3.11+
mkdir -p ~/litex-src && cd ~/litex-src
curl -O https://raw.githubusercontent.com/enjoy-digital/litex/master/litex_setup.py
python litex_setup.py --init --install
pip install amaranth meson

# FPGA toolchain: yosys, nextpnr-ecp5, ecppack, openFPGALoader
# Easiest: oss-cad-suite (https://github.com/YosysHQ/oss-cad-suite-build)

# RISC-V cross compiler (macOS):
brew install riscv64-elf-gcc
# (the riscv-software-src/riscv tap's riscv-tools is broken -- patch
#  failure against current binutils; use the homebrew-core formula)
```

## Build and program

```sh
conda activate litex-ecp5
python firmware/build.py --fpga-id 0     # defaults to the SAT solver example
openFPGALoader -b ecpix5 /tmp/cloud-fpga-build/gateware/cloud_fpga_soc_board0.bit
```

This builds the Etherbone platform; `MRG_PLATFORM=cpu python firmware/build.py ...`
builds the CPU platform (which also needs the RISC-V cross compiler above).
A board on the Etherbone platform answers ping and Etherbone on UDP 1234,
not TCP: talk to it through a host agent with Etherbone support or an
Etherbone client (ETHERBONE.md).

## LED codes

| LED | Etherbone platform (default) | CPU platform |
|-----|------------------------------|--------------|
| D5 | blinking: heartbeat | blinking ~1.5 Hz: SoC clock running |
| D6 | identity valid | debug bit 0: main() reached |
| D7 | Ethernet link up (live) | debug bit 1: lwIP netif up |
| D8 | identity invalid (placeholder or bad image) | debug bit 2: request received |
| D9 | Etherbone activity (50 ms per record) | debug bit 3: listening / response sent |

Etherbone platform: healthy idle is D5 blinking, D6 + D7 on, D9 flickering
with traffic. D8 on means no valid identity: the board stays silent.

CPU platform: healthy idle after boot is D5 blinking, D6 + D7 + D9 on. D7 +
D9 on with D6 off (code `0x0A`) means the firmware found no valid identity
and halted: the bitstream was flashed without the identity patch.

## Host network setup (macOS dev machine; resets on reboot)

```sh
sudo ifconfig <iface> 192.168.1.1 netmask 255.255.255.0
sudo arp -s 192.168.1.101 02:00:00:00:00:01
ping 192.168.1.101          # expect ~1-6 ms replies (ICMP: LiteEth, or lwIP on the CPU platform)
```

If ping fails: check D6/D7 lit (both platforms), `status: active` on the interface, ARP
entry not `(incomplete)`, both USB cables connected. On Linux hosts the
equivalents live in infra/netplan and infra/udev.

## Known quirks

- CPU platform: occasional ~1 s response on a fresh TCP connection: SYN
  retransmit caused by lwIP's small PCB pool (tuned for 16 KB SRAM).
  Harmless.
- Etherbone platform: LiteEth's MAC does not filter by destination MAC, so
  a frame to another unicast MAC carrying the board's IP is answered.
  Harmless on a switched LAN with unique IPs (firmware/ETHERBONE.md).
- `/tmp` build dir is wiped on macOS reboot; rerun build.py.
- The bitstream loads into volatile SRAM config: reprogram after every
  board power cycle.
