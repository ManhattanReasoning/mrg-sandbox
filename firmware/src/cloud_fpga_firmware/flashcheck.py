"""Does a bitstream let the fabric clock the SPI configuration flash?

The build pipeline only ever gives a user design the flash through the
read-only guard (spiflash.py, flashguard.py, primitives.py). A bitstream
built anywhere else -- uploaded from a user's own machine, say -- carries no
such promise, so a service that loads such bitstreams onto shared boards
should look at the bitstream itself.

The flash's clock is the dedicated MCLK pin. After configuration only the
fabric can drive it, and only through the USRMCLK primitive, which shows up
in the unpacked configuration as ``CCLK.MODE USRMCLK``. Without it the flash
gets no clock edge, so it cannot receive any command at all, write or read.
That single setting is therefore the test: a bitstream without it cannot
touch the flash; one with it can, and is only safe if the platform's
pipeline built it. (The base SoC never uses USRMCLK; a design built with
the spiflash ports does.)

Needs ecpunpack (prjtrellis) on PATH.

CLI:
    python -m cloud_fpga_firmware.flashcheck BITSTREAM [BITSTREAM ...]
exits 1 if any bitstream drives the flash clock, 0 otherwise.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_USRMCLK = re.compile(r"^enum: CCLK\.MODE USRMCLK\s*$", re.MULTILINE)


def config_drives_flash_clock(config_text: str) -> bool:
    """True if an ecpunpack text config routes the fabric to MCLK."""
    return bool(_USRMCLK.search(config_text))


def bitstream_drives_flash_clock(bitstream) -> bool:
    """True if the bitstream lets user logic clock the SPI flash."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "unpacked.config"
        subprocess.run(
            ["ecpunpack", str(bitstream), str(out)],
            check=True,
            capture_output=True,
        )
        return config_drives_flash_clock(out.read_text())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("bitstreams", nargs="+")
    args = parser.parse_args(argv)
    bad = 0
    for path in args.bitstreams:
        drives = bitstream_drives_flash_clock(path)
        verdict = "DRIVES the flash clock (USRMCLK)" if drives else "no flash access"
        print(f"{path}: {verdict}")
        bad |= drives
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
