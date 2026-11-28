"""Which network-identity scheme a finished build uses.

Since mrg-sandbox's flash-time identity change, the SoC keeps its MAC/IP in a
small read-only memory of its own (``IDENTITY_BASE``, one DP16KD of 512 x
32-bit words), filled at build time with a fixed, random *placeholder*; the
board host patches the flashed board's identity over it
(``cloud_fpga_firmware.identity`` is the patch tool). LiteX writes that memory's init
file next to the bitstream as ``gateware/<soc>_identity.init``, one 8-digit
hex word per line -- byte-identical to ``identity_placeholder.hex``.

An older build image has no identity ROM: its firmware bakes ``FPGA_ID`` in
as the MAC/IP instead. ``detect_identity`` tells the two apart, so whoever
flashes the bitstream knows which scheme it uses.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .errors import GatewareBuildError

# The same file the SoC build fills the identity ROM with (one copy, in the
# parent package).
PLACEHOLDER_PATH = Path(__file__).resolve().parent.parent / "identity_placeholder.hex"
# `ecpbram -g identity_placeholder.hex -w 32 -d 512 -s 1296191305`. Fixed
# forever; the host agent pins the same digest.
PLACEHOLDER_SHA256 = "e54a7cffc8d2a54a770774b89a03d968002ca0e68c7a33223a90e2660201a54d"

#: The bitstream carries the placeholder; the host patches identity at flash.
FLASH_TIME = "flash-time"
#: The firmware baked ``FPGA_ID`` in (an image without the identity ROM).
BUILD_TIME = "build-time"


def _words(text: str) -> list[int]:
    return [int(tok, 16) for tok in text.split()]


def placeholder_words() -> list[int]:
    """The pinned placeholder (checked against ``PLACEHOLDER_SHA256``)."""
    raw = PLACEHOLDER_PATH.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != PLACEHOLDER_SHA256:
        raise RuntimeError(
            f"{PLACEHOLDER_PATH} has sha256 {digest}, expected {PLACEHOLDER_SHA256}"
        )
    return _words(raw.decode())


def detect_identity(build_dir: Path) -> str:
    """Return ``FLASH_TIME`` if the build's SoC has the identity ROM, else
    ``BUILD_TIME``.

    Raises:
        GatewareBuildError: The SoC has an identity ROM, but its contents are
            not the pinned placeholder. The board host would refuse to flash
            it, so the build is failed here with the reason instead.
    """
    inits = sorted((build_dir / "gateware").glob("*_identity.init"))
    if not inits:
        return BUILD_TIME
    found = _words(inits[0].read_text())
    if found != placeholder_words():
        raise GatewareBuildError(
            stage="build_gateware",
            message=(
                "The SoC's identity ROM does not hold the pinned identity "
                "placeholder; the board host could not give this bitstream a "
                "board identity. The SoC build and this check disagree "
                "on the placeholder."
            ),
            log=f"{inits[0].name}: {len(found)} words, first "
            f"{found[0] if found else 0:08x}",
        )
    return FLASH_TIME
