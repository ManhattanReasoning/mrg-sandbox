# The Etherbone platform (no CPU)

The Etherbone platform is the default (`MRG_PLATFORM` unset, empty or
`etherbone`). It builds the board's control plane without the
VexRiscv CPU and its lwIP firmware: LiteEth's hardware UDP/IP stack answers
Etherbone on UDP port 1234 and masters the same Wishbone bus the firmware
used to. The user-design contract, `USER_BASE`, the GPIO pins, the
read-only SPI flash ports (`spiflash_*`, through the same guard and read
engine), the pin-level primitive check, the flash-time identity patch and
the bitstream file name are unchanged.
`MRG_PLATFORM=cpu` still builds the CPU platform exactly as before, for
designs and tools that need it; it was the default until the Etherbone
platform passed its hardware soak.

The host agent translates the cloud's protocol v2 into Etherbone, so the SDK,
the API and the orchestrator do not see the difference. A host agent without
Etherbone support cannot reach a board running this platform: only an
Etherbone client can.

## Build

    python -m cloud_fpga_firmware.soc --user-design user_design.v --build-dir build

or through the compiler pipeline or `firmware/build.py`, which build this
platform unless `MRG_PLATFORM=cpu` is set. There are no CSR headers and no firmware, so the pipeline
records `generate_headers` and `compile_firmware` as `skipped` on the stage
timeline, `--headers-only` is a no-op and `--rom-init` is ignored. The
result is `build/gateware/cloud_fpga_soc.bit`, carrying the identity
placeholder like the CPU platform's; `cloud_fpga_firmware.identity patch`
works on it unchanged.

## Wire protocol

Etherbone over UDP, port 1234, to the board's IP (from its identity image).
Replies always go to UDP port 1234 of the sender, so a host uses one socket
bound to port 1234 per board.

- **One record per packet**, at most 255 writes and 255 reads (Etherbone's
  8-bit counts), and a record payload (write base + writes, base-return
  address + reads) of at most 256 words: one write paired with reads takes
  at most 253 of them. A probe (flags bit 0) must carry at least one padding
  word after the 8-byte header, or LiteEth sends no reply.
- A read record's reply is a write record whose base address is the
  request's base-return address: use it as the request's tag.
- Records run in the order they arrive.
- Requests that are malformed (not exactly one record of the length its
  header gives, a bad magic, a receive error), or that arrive while the RX
  FIFO has no room for a maximum-size request, are dropped whole and
  counted (`RX_MALFORMED`, `RX_DROPS`). They are never partly executed.
- ARP: the board keeps the host's ARP entry (no 1 s cache clear). The host
  should send with `MSG_CONFIRM` so its own entry does not go stale while
  the board is busy (see "ARP under load" below).
- No IP broadcast. ICMP echo works.

## Address map (byte addresses, 32-bit words)

| Base | Size | What |
|---|---|---|
| `0x90000000` | 2 KB | user design (unchanged: `USER_BASE`, through `WishboneCDC`) |
| `0xA0000000` | 2 KB | identity ROM, read-only (the patched image: MAC, IP, board id) |
| `0xC0000000` | 64 B | status block, below |

Anything else answers `0xFFFFFFFF` at once and counts a `BUS_ERRORS`.

A user design that does not ack within 2^16 sys cycles (1.3 ms) gets the
access answered with `0xFFFFFFFF` and counted (`USER_TIMEOUTS`). While that
access is still waiting for the design (`USER_STALLED`), further user-region
accesses are refused at once with `0xFFFFFFFF` instead of each waiting out
the timeout, so the status block and identity stay readable and a packet of
255 reads costs 1.3 ms, not 0.3 s. When the design finally acks, the stale
answer is discarded and the region works again.

## Status block (`0xC0000000`, platform version 3)

| Word | Name | |
|---|---|---|
| 0 | MAGIC | `0x4D524745` ("MRGE") |
| 1 | VERSION | 3 |
| 2 | LINK | PHY link state, `phy.h` `PHY_STATE_*` layout, live (polled every 100 ms) |
| 3 | IDENTITY | bit 0 valid, bit 1 invalid, bit 2 loaded |
| 4 | SEQ | read/write scratch: write it last in a packet and read it back |
| 5 | USER_TIMEOUTS | user accesses answered `0xFFFFFFFF` (timeout or refused while stalled) |
| 6 | USER_STALLED | bit 0: a user access is still waiting for the design's ack |
| 7 | RX_DROPS | requests dropped whole for lack of room |
| 8 | RX_PACKETS | requests admitted |
| 9 | BUS_ERRORS | accesses outside every region |
| 10 | PHY_BOOT | reg 18 << 16 \| BMCR as read at power-up, before any fix |
| 11 | PHY_LIVE | reg 18 << 16 \| BMCR from the latest poll |
| 12 | UPTIME_MS | milliseconds since configuration |
| 13 | RECORDS | records executed (after a lost reply, tells the host what ran) |
| 14 | RX_MALFORMED | requests dropped whole as malformed |
| 15 | | 0 |

## Identity

`identity_rom.py`: the same 512 x 32 placeholder memory as the CPU
platform, with **one read port**, so it stays a single block RAM the patch
tool can find (`tests/sim/test_eb_bitstream.py` builds a bitstream and checks
the patch changes exactly one BRAM). A loader reads words 0-7 after
configuration and applies `identity.h`'s checks (magic, version, check word,
MAC high bits zero). Only then does the PHY's receive stream reach the MAC,
with the MAC and IP from the ROM: a board with the placeholder or a
corrupted image never answers ARP and never claims an address.

## PHY

`mdio.py` does in gateware what the firmware's `phy_init()` did: find the
LAN8720A (address 1, then 0-31), and if it strapped to MODE=000
(auto-negotiation off, 10 half), set MODE=111 in reg 18 and soft-reset, then
wait up to 3 s for the link. It keeps polling every 100 ms, so `LINK` is
live (the firmware's was a boot snapshot), and publishes the registers it
saw at power-up and now (`PHY_BOOT`, `PHY_LIVE`). No PHY found: `LINK` says
so and the search repeats every second. The MDIO frames are checked bit by
bit against a LAN8720A model in `tests/unit/test_mdio.py`.

## LEDs (active low)

| LED | CPU platform | Etherbone platform |
|---|---|---|
| D5 | heartbeat | heartbeat |
| D6-D9 | boot progress code | D6 identity valid, D7 link up (live), D8 identity invalid, D9 Etherbone activity (50 ms per record) |

## Fixes and findings relative to stock LiteEth

- **RX admit/drop FIFO** (`EtherboneRxFifo`, 2048 words) between
  the UDP port and the Etherbone decoder. Stock LiteEth has none: when the
  record buffer is full, back-pressure reaches the MAC, which cannot stall
  the PHY, so beats are lost mid-packet; a lost `last` merges two requests
  and wedges the receiver until the FPGA is reloaded. The end-to-end sim
  reproduces that wedge with the stock core
  (`test_stock_etherbone_wedges_where_the_platform_does_not`,
  `MRG_LONG_SIMS=1`). The FIFO also validates each request's length against
  its record header before anything executes.
- **Write-then-read records** (LiteEth bug, fixed in `RecordReceiver`): stock
  LiteEth does not consume the base-return-address word of a record that
  has both writes and reads, so it is executed as the first read address,
  the reply is shifted by one word and the leftover word corrupts the next
  request. Read-only and write-only records were not affected.
- **ARP under load**: the board's ARP entry for the host never ages out. The
  ARP *reply* path is LiteEth's; the sim answers an ARP request in the
  middle of streaming every time, but on hardware the host must still send
  with `MSG_CONFIRM` (prototype finding).
- **Record larger than the record FIFO** (stock LiteEth): `RecordReceiver`
  buffers a whole record's payload in a FIFO of `buffer_depth` + 1 words
  before running it. A payload of 258 or more words (1 write + 255 reads)
  never fits: the FIFO waits for a `last` that cannot enter, and Etherbone
  stops answering until the FPGA is reloaded (seen on hardware, while ICMP
  still answered). The RX FIFO now admits at most 3 + 256 words per request
  and drops a larger one whole (`RX_MALFORMED`)
  (`test_record_larger_than_the_record_fifo`).
- **RMII inter-frame gap** (stock LiteEth): `LiteEthMACGap` defaults to 12
  PHY-clock cycles, but `LiteEthPHYRMII` takes 4 cycles per byte at
  100 Mbit/s, so frames queued back to back left 3 byte times apart instead
  of 12, and the link partner dropped them. This was the prototype's
  "missing reply on a record-size change". A reply that is ready before the
  previous one has gone (a shorter or faster record behind longer ones,
  3+ requests in flight) was lost 7-10 times in 10 on hardware, and never
  in simulation, because the host model takes any frame. `set_rmii_tx_gap`
  sets 48 cycles at 100 Mbit/s and 480 at 10
  (`tests/unit/test_rmii_tx_gap.py`). No reply has been lost on hardware
  since. The host could mix record sizes again; it still pads to equal
  sizes, which costs little.

## Tests

    # migen only (CI): MDIO, identity loader, bus/status
    python -m pytest firmware/tests/unit
    # Verilator end to end (toolchain image; skipped without liteeth/verilator)
    python -m pytest firmware/tests/sim
    MRG_LONG_SIMS=1 python -m pytest firmware/tests/sim        # + stock comparison
    MRG_BITSTREAM_TESTS=1 python -m pytest firmware/tests/sim  # + bitstream patch
