#!/usr/bin/env python3
"""Lightweight one-shot local build: full bitstream for one FPGA node.

Convenience wrapper around the firmware build primitives for manual board
bring-up, with no orchestrator involved. The Droplet orchestrator drives the
same four steps through its compiler stages (orchestrator/.../compiler); this
script is the no-orchestrator path, useful until the host agent is set up.

Steps:
  1. Export the user design (Amaranth) to user_design.v.
  2. Generate CSR headers and build the LiteX software libraries.
  3. Cross-compile the Wishbone-bridge firmware (make -C sw).
  4. Build the gateware with the firmware baked into ROM.
  5. With --fpga-id N: patch board N's network identity into a copy of the
     bitstream (cloud_fpga_firmware.identity; needs ecpunpack/ecpbram/ecppack).

On the Etherbone platform (the default; MRG_PLATFORM, HARDWARE.md "Platforms
and transport") there is no CPU, so steps 2 and 3 are skipped and step 4
builds eb_soc.py's SoC. MRG_PLATFORM=cpu runs all five.

Usage:
    conda activate litex-ecp5      # or any env with LiteX-from-git
    python firmware/build.py [--design ../examples/sat_solver/design.py] \
        [--fpga-id 0]
    MRG_PLATFORM=cpu python firmware/build.py ...   # the CPU platform

Output:
    /tmp/cloud-fpga-build/gateware/cloud_fpga_soc.bit         (placeholder)
    /tmp/cloud-fpga-build/gateware/cloud_fpga_soc_board0.bit  (with --fpga-id 0)

Program with:
    openFPGALoader -b ecpix5 /tmp/cloud-fpga-build/gateware/cloud_fpga_soc_board0.bit
"""

import argparse
import os
import subprocess
import sys

FIRMWARE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(FIRMWARE_DIR, "src"))

# Class auto-detected from the module (the SAT solver's Wishbone slave).
DEFAULT_DESIGN = os.path.join(
    FIRMWARE_DIR, "..", "examples", "sat_solver", "design.py"
)


def main():
    from cloud_fpga_firmware.export import export_user_design
    from cloud_fpga_firmware.memmap import PLATFORM
    from cloud_fpga_firmware.soc import DEFAULT_BUILD_DIR, build_soc

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--design",
        default=DEFAULT_DESIGN,
        help="path to the user's design.py "
        "(default: the SAT solver example; top-level design auto-detected)",
    )
    parser.add_argument("--build-dir", default=DEFAULT_BUILD_DIR)
    parser.add_argument(
        "--fpga-id",
        type=int,
        default=None,
        help="optional board id: also write cloud_fpga_soc_board<id>.bit with "
        "that board's identity (MAC 02:00:00:00:00:(01+id), IP "
        "192.168.1.(101+id)) patched in, as the lab host does at flash time. "
        "The plain cloud_fpga_soc.bit carries the placeholder and never joins "
        "the network.",
    )
    args = parser.parse_args()
    if args.fpga_id is not None:
        from cloud_fpga_firmware.identity import board_network

        try:
            board_network(args.fpga_id)
        except ValueError as e:
            parser.error(str(e))

    build_dir = args.build_dir

    # 1. User design -> user_design.v
    v_path = export_user_design(args.design, os.path.join(build_dir, "gateware"))
    bit = os.path.join(build_dir, "gateware", "cloud_fpga_soc.bit")

    if PLATFORM == "etherbone":
        # No CPU: no headers, no firmware, no ROM image (eb_soc.py).
        from cloud_fpga_firmware.eb_soc import build_eb_soc

        print("[gateware] Etherbone platform (no CPU) ...")
        build_eb_soc(v_path, build_dir)
    else:
        _build_cpu(v_path, build_dir, build_soc)
    print(f"[done] {bit} (identity placeholder; patch before flashing)")

    # 5. Optional: flash-time identity patch for one board.
    if args.fpga_id is not None:
        from cloud_fpga_firmware.identity import patch_bitstream

        out = os.path.join(build_dir, "gateware",
                           f"cloud_fpga_soc_board{args.fpga_id}.bit")
        res = patch_bitstream(bit, args.fpga_id, out)
        print(f"[identity] {out} (ip {res.board.ip_str}, "
              f"mac {res.board.mac_str})")


def _build_cpu(v_path, build_dir, build_soc):
    """Steps 2-4 on the CPU platform (MRG_PLATFORM=cpu)."""
    sw_dir = os.path.join(FIRMWARE_DIR, "sw")
    rom_bin = os.path.join(sw_dir, "firmware_rom.bin")

    # 2. CSR headers + LiteX libraries (no gateware yet).
    print("[headers] generating CSR headers and LiteX libraries ...")
    build_soc(v_path, build_dir=build_dir, compile_gateware=False)

    # 3. Firmware. Clean first so a firmware_rom.bin left over from a build
    # against different generated headers is never reused. The firmware is
    # board-independent: it reads MAC/IP from the identity ROM at boot.
    print("[firmware] compiling firmware_rom.bin ...")
    subprocess.run(
        ["make", "-C", sw_dir, "clean", "firmware_rom.bin",
         f"BUILD_DIR={build_dir}"],
        check=True,
    )

    # 4. Gateware with firmware in ROM.
    build_soc(v_path, build_dir=build_dir, rom_init_bin=rom_bin)


if __name__ == "__main__":
    main()
