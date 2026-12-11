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
bonus the running base SoC serves the lyrics over the Wishbone-TCP bridge
(port 1234): from the FPGA LAN you can read its user region back and get the
song.

Since the flash-time identity change (see `../HARDWARE.md`, "Board identity"),
the firmware no longer has a compile-time `FPGA_ID`: it reads its MAC/IP from
the identity ROM, which every build fills with a placeholder. The base image
gets its sentinel identity the same way the lab host gives a user bitstream
its board's identity, by patching the ROM, only done once here and committed.

**`base.bit` is flashed as is.** It is already patched, so it no longer
contains the placeholder, and running the identity patch on it is refused.
The reset path must skip the flash-time patch.

## The base image also fixes the PHY

The committed `base.bit` was rebuilt (2026-12, in the sandbox image) with the firmware from the
live-VGA change. That firmware brings the LAN8720A up at 100 Mbit/s full
duplex at boot when the PHY came out of power-up with auto-negotiation off
(`../sw/phy.h`, `../README.md` "Ethernet PHY bring-up"). Every reset and
release flashes this image, so a board picks the fix up on its first reset
after a power cycle, whatever design it runs next. The PHY keeps the setting
until it loses power.

The previous image predated the identity ROM (old `-DFPGA_ID=64`). This one
carries the ROM, patched to board 64 as described above.

Build record for the committed file:

| | |
|---|---|
| `base.bit` sha256 | `17126cd52bafadb8e6dd…` (`sha256sum firmware/base/base.bit` for the full hash) |
| unpatched `cloud_fpga_soc.bit` sha256 | `68bb410e0412038e5660…` |
| `firmware_rom.bin` sha256 | `8546b413de4612fa…` (39960 bytes) |
| LiteX / LiteEth | `722f8ea2…` / `276c9e37…`, the `sandbox/Dockerfile` pins |
| Gateware tools | the sandbox image's own toolchain (`mrg-sandbox@sha256:6ecaf8ad…`, linux/arm64): Yosys 0.66+105, nextpnr-0.10-80, its prjtrellis for the patch |
| Hardware check | on a board whose PHY was at 10 half: after this image, 100 full (2026-12-11) |
| Identity patch | board 64, 256 config lines in one BRAM; patching the result again is refused (no placeholder left) |

With YoWASP, `yowasp-ecpbram` doesn't mount the Trellis database (its
`ecpunpack`/`ecppack` do). Wrap it so it runs `ecpbram.wasm` with
`resources=["share"]`, or use the image's native prjtrellis.

## Building `base.bit` (one-time, committed to the repo)

Requires the `litex-ecp5` toolchain env (Amaranth → Yosys → nextpnr-ecp5 →
ecppack) plus `ecpunpack`/`ecpbram` for the identity patch. Build once and
commit the artifact. Rebuild only when the base image's firmware should
change; the 2026-12 rebuild was for the PHY fix.

```bash
conda activate litex-ecp5

python firmware/build.py --design firmware/base/design.py --fpga-id 64
cp /tmp/cloud-fpga-build/gateware/cloud_fpga_soc_board64.bit firmware/base/base.bit
git add firmware/base/base.bit     # ships via git pull
```

(An unpatched placeholder build would also be safe as a reset image, since its
firmware never brings up the network, but it would lose the lyrics-over-TCP
easter egg.)

On the droplet the orchestrator reads `BASE_BITSTREAM_PATH`
(default `/opt/cloud-fpga/firmware/base/base.bit`).
