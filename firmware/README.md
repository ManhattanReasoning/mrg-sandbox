# firmware

LiteX SoC definition and bare-metal firmware for each ECP5-5G FPGA node. This is synthesized and flashed to hardware — it is not deployed as a service.

## Structure

- `src/cloud_fpga_firmware/eb_soc.py` — the CPU-free Etherbone platform (LiteEth hardware UDP/IP + Etherbone), **the default** (see [ETHERBONE.md](ETHERBONE.md) and HARDWARE.md, "Platforms and transport")
- `src/cloud_fpga_firmware/soc.py` — the CPU platform (VexRiscv CPU, LiteEth MAC, Wishbone bus, PLL), built with `MRG_PLATFORM=cpu`
- `sw/` — bare-metal C firmware compiled for the VexRiscv RISC-V CPU (CPU platform only); handles ethernet initialization and Wishbone packet routing
- `src/cloud_fpga_firmware/compiler/` — the design → bitstream pipeline (see below)
- `src/cloud_fpga_firmware/identity.py` — board network identity: the identity ROM image format and the flash-time bitstream patch tool (see HARDWARE.md, "Board identity")
- `constraints/` — ECP5 pin constraint file (.lpf) mapping signal names to physical board pins (*Note:  Claude said this is used but not sure where we did already. Remove if you end up not needing it.*)
- `tests/unit/` — Python tests asserting SoC parameters and Wishbone address map correctness
- `tests/sim/` — Amaranth simulation testbenches for the Wishbone interface contract

## Building a design into a bitstream

`cloud_fpga_firmware.compiler` is the full pipeline: export the user design,
generate the SoC headers, compile the Wishbone-bridge firmware, then
synthesize, place, route and pack the SoC (plus re-clocked copies of the
bitstream at every user clock the PLL can reach without a rebuild). On the
Etherbone platform, the default, there is no CPU: the header and firmware
stages are recorded as `skipped` and the SoC is built without a ROM image.
Set `MRG_PLATFORM=cpu` in the pipeline's environment to build the CPU
platform instead. It is the
same code the managed cloud builds run, and what `mrg run --local` runs inside
the `mrg-sandbox` image, so a local build and a cloud build of one design go
through identical steps.

```sh
# inside ghcr.io/manhattanreasoning/mrg-sandbox
python -m cloud_fpga_firmware.compiler --design design.py --build-dir build \
  --timeline build/timeline.jsonl --result build/result.json --built-hz 50000000
```

or from Python: `from cloud_fpga_firmware.compiler import run_pipeline`. The
package is stdlib-only (the toolchain is reached through subprocesses), and
`cloud_fpga_firmware.compiler.project` validates multi-file source bundles with
no toolchain at all.

The pipeline caps each stage's memory and time; it does not sandbox the
design. An Amaranth design is a Python program and runs with the privileges
of the process that builds it, so run untrusted designs as an unprivileged
user with nothing secret in reach (the cloud service does).

## Exporting multiple Verilog files

The exporter accepts supporting module files and include directories:

```sh
python -m cloud_fpga_firmware.export --design project/design.v \
  --source project/rtl/child.v --include-dir project/include --out build/gateware
```

Repeat `--source` for each additional `.v` compilation unit and `--include-dir`
for header search paths. Include-directory paths must use letters, digits,
underscores, hyphens, dots, and slashes (Yosys does not unquote `-I` paths).
All supplied modules participate in Wishbone top-module detection; `--top`
selects one when more than one matches. Headers should be included by the
Verilog source, not passed as separate modules. Existing single-file calls
keep working. Python helper imports already resolve beside the design file;
the cloud source-bundle feature supplies those files to the exporter.

## Peripherals a user design can reach

A user design sees nothing but its ports: the Wishbone slave contract, plus
optional peripheral ports the SoC wires for it (HARDWARE.md has the details):

- `gpio_i` / `gpio_o` / `gpio_oe`: the 20 signal pins of header J39
  (`gpio.py`).
- `spiflash_cs_n`, `spiflash_sck`, `spiflash_dq_o[3:0]`, `spiflash_dq_oe[3:0]`,
  `spiflash_dq_i[3:0]` (and optionally `spiflash_blocked`): **read-only**
  access to the 16 MB SPI configuration flash through the platform's
  command filter (`spiflash.py`, `flashguard.py`; example in
  `examples/spiflash_read/`).
- or, instead, `spiflash_rd_*`: a byte stream from the platform's read
  engine, quad (0x6B, about 12.5 MB/s) when the flash's QE bit is set and
  single-line (0x03, about 3.1 MB/s) otherwise, with the mode it picked in
  `spiflash_rd_mode` (`flashreader.py`; example in
  `examples/spiflash_quad/`).

Designs may not instantiate pin-level primitives (I/O buffers, `USRMCLK`,
JTAG, SerDes, global reset) or use `LOC` attributes; the export and SoC
stages refuse them (`primitives.py`).

## Bridge wire protocol: bulk reads (protocol version 2)

This is the CPU platform's transport (`MRG_PLATFORM=cpu`). On the Etherbone
platform, the default, the board speaks Etherbone over UDP instead, and the
host agent translates protocol v2 into it, so clients see the same ops and
replies (ETHERBONE.md).

The Wishbone-over-TCP bridge (`sw/wishbone_tcp.c`) answers, besides plain
writes (`0x01`, `0x81` fixed-address) and reads (`0x02`):

| Op | Request (after the 8-byte header) | Reply |
| --- | --- | --- |
| `0x05` INFO | length 0, address 0, no data | 5 words: `0x4D524746` ("MRGF"), version `2`, capability bits (1 FIFO read, 2 sweep, 4 dirty sweep), `max_dirty_pages << 16 \| region_words`, Ethernet link state (see below). Clients must accept 4 or more |
| `0x82` FIFO read | address = one register; data `[count]` | that register read `count` times (up to 2^24-1 words) |
| `0x03` sweep | address = window; data `[page_reg, first_page, n_pages, words_per_page]` | per page: write the page number to `page_reg`, read the window |
| `0x04` dirty sweep | address = window; data `[page_reg, dirty_base, n_pages, words_per_page]` | reads (and so clears) the design's dirty bitmap, then per dirty page: its index word, then its words; 0 words if nothing changed |

Replies keep the usual format (status byte, 24-bit word count, words), so the
host agent and the API relay them unchanged. Firmware before version 2
answers `0x05`, `0x03` and `0x04` with an error, which is how clients detect
it, but reads `0x82` as a plain incrementing read: never send `0x82` without
checking INFO first. Long replies are generated as they are sent, into a
4 KB transmit ring that lwIP sends from without copying (`sw/wb_engine.h`,
`sw/wb_stream.h`; tested natively in `tests/unit/native/`).

## Ethernet PHY bring-up

The boards' LAN8720A PHYs latch MODE = 000 at power-up: 10BASE-T half duplex
with auto-negotiation off (register 0 = 0x0000, register 18 = 0x6001,
register 31 = 0x0044). At boot, before lwIP starts, the firmware reads the
PHY over MDIO (LiteEth's bit-banged `ethphy_mdio` CSRs). **Only if
auto-negotiation is off**, it sets MODE = 111 in register 18 (keeping the
PHY address), soft-resets the PHY (register 0 = 0x8000), and waits up to
3 s for the link (`sw/phy.h`; native tests in `tests/unit/native/test_phy.py`).
With the lab switch that gives 100 Mbit/s full duplex. No PHY answering, or
no link in time, leaves things as they are; boot never hangs.

The PHY keeps this setting until it loses power: a reflash doesn't reset it.
So once a board has run this firmware, it stays at 100/full, even under
older bitstreams, until it is power cycled. The fifth INFO word reports
the result:

- bits 2..0: register 31's speed (1 = 10 half, 5 = 10 full, 2 = 100 half,
  6 = 100 full)
- bit 3: link up
- bit 4: switched to auto-negotiation at this boot
- bit 5: no PHY found
- bits 12..8: PHY address

The gap between transmitted frames follows the speed: 15 us at 100 Mbit/s,
120 us otherwise.
