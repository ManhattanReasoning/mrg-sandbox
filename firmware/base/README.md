# Base reset image

`base.bit` is the **design-less bitstream flashed on every reset / session
release**. Its only job is to reconfigure the FPGA fabric, which wipes the
previous user's design and any data they left in block RAM so the next user
cannot read it. The orchestrator flashes it via the normal host flash path
(`handle_reset` → `host.flash`), so a reset is just "flash the base image."

## Why one image for all boards

The base SoC's logic is meaningless — **nothing ever talks to it.** The very
next action after a reset is always a `build_and_program` that flashes a fresh,
correctly-addressed per-board bitstream. So the MAC/IP in the base image is
never used, and a single `base.bit` is reused for every board. It carries a
**sentinel identity** whose MAC/IP falls *outside* the real per-board range
(`192.168.1.101–110`) so idle boards sharing the image can't collide with a
live board on the LAN.

`design.py` is the source: a no-op Wishbone B4 slave (same contract as
`examples/hello_wishbone`) whose 512×32-bit user region BRAM is preloaded with
the lyrics of *Garota de Ipanema* as an easter egg. A JTAG readback of an idle
board reveals Tom Jobim; nothing else.

## Sentinel identity

The identity formula is `MAC 02:00:00:00:00:(01+id)` / `IP 192.168.1.(101+id)`,
so the base uses the sentinel **board id 64** (the song's 1964 release year) →
`192.168.1.165` / `02:00:00:00:00:41`, outside the live `101–110` range. As a
bonus the running base SoC serves the lyrics over Etherbone (UDP port 1234,
`../ETHERBONE.md`): from the FPGA LAN you can read its user region back and
get the song. (Every idle board shares that address, so which one answers
depends on the switch.)

Since the flash-time identity change (see `../HARDWARE.md`, "Board identity"),
the SoC no longer has a compile-time `FPGA_ID`: it reads its MAC/IP from
the identity ROM, which every build fills with a placeholder. The base image
gets its sentinel identity the same way the lab host gives a user bitstream
its board's identity, by patching the ROM, only done once here and committed.

**`base.bit` is flashed as is.** It is already patched, so it no longer
contains the placeholder, and running the identity patch on it is refused.
The reset path must skip the flash-time patch.

## The base image is on the Etherbone platform and fixes the PHY

The committed `base.bit` is built on the Etherbone platform, the default
since 2026-12 (`../HARDWARE.md`, "Platforms and transport"). Its gateware
MDIO state machine (`mdio.py`) brings the LAN8720A up at 100 Mbit/s full
duplex at boot when the PHY came out of power-up with auto-negotiation off,
as the CPU firmware did before. Every reset and release flashes this image,
so a board picks the fix up on its first reset after a power cycle, whatever
design it runs next. The PHY keeps the setting until it loses power.

The previous image (CPU platform, VexRiscv + the live-VGA firmware;
`base.bit` sha256 `17126cd52bafadb8e6dd…`) is in git history at commit
`e01256b`; `MRG_PLATFORM=cpu` with the build below reproduces that kind of
image. Either one works as a reset image: the base is flashed with no
identity of its own and addressed by nobody.

Build record for the committed file:

| | |
|---|---|
| `base.bit` sha256 | `0a3b7b6ebe66656f3a5e44d4f4c167d426fbaf01934b44b09bf0ca3fd7544940` |
| unpatched `cloud_fpga_soc.bit` sha256 | `ab2aa61a76adc18429e1b1a207c1b4e8fdcd752d894c43249d9eee908f51a51c` |
| Platform | Etherbone (`MRG_PLATFORM` unset), no CPU, no firmware ROM |
| LiteX / LiteEth | `722f8ea2…` / `276c9e37…`, the `sandbox/Dockerfile` pins |
| Gateware tools | the sandbox image's own toolchain (`mrg-sandbox:00dc6b8e75ff`, `sha256:bbc35dd9…`, run as linux/arm64): Yosys 0.66+105, nextpnr-0.10-80, its prjtrellis for the patch |
| Timing | control clock 110.7 MHz, user clock 346.6 MHz, Ethernet 99.3 MHz, all against 50 MHz; 11 DP16KD |
| Identity patch | board 64, 256 config lines in one BRAM (`.bram_init 13`); patching the result again is refused (no placeholder left) |
| Hardware check | loaded on a board through the host agent's reset path (2026-12-13): status block magic `MRGE`, identity valid and loaded, link 100 full, answering at the sentinel address |

With YoWASP, `yowasp-ecpbram` doesn't mount the Trellis database (its
`ecpunpack`/`ecppack` do). Wrap it so it runs `ecpbram.wasm` with
`resources=["share"]`, or use the image's native prjtrellis.

## Building `base.bit` (one-time, committed to the repo)

Requires the toolchain (Amaranth → Yosys → nextpnr-ecp5 → ecppack) plus
`ecpunpack`/`ecpbram` for the identity patch; the sandbox image has all of
them. Build once and commit the artifact. Rebuild only when the base image's
platform should change; the 2026-12 rebuilds were for the PHY fix and then
for the move to the Etherbone platform.

```bash
# inside ghcr.io/manhattanreasoning/mrg-sandbox, from a checkout of this repo
python firmware/build.py --design firmware/base/design.py --fpga-id 64 --build-dir /tmp/b
cp /tmp/b/gateware/cloud_fpga_soc_board64.bit firmware/base/base.bit
git add firmware/base/base.bit     # ships via git pull
```

(An unpatched placeholder build would also be safe as a reset image, since it
never joins the network, but it would lose the lyrics easter egg.)

On the droplet the orchestrator reads `BASE_BITSTREAM_PATH`
(default `/opt/cloud-fpga/firmware/base/base.bit`).
