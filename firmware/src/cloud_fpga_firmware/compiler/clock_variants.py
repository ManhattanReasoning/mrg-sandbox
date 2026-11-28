"""Re-clock a finished build without re-running place-and-route.

The SoC's one ECP5 PLL has two outputs sharing a VCO: CLKOP drives the fixed
50 MHz control plane (cd_sys) and CLKOS drives the user design (cd_user), see
``cloud_fpga_firmware.crg``. The user clock is therefore VCO / CLKOS_DIV, and
that divider is a single word in nextpnr's textual ``.config`` -- two words,
counting the matching coarse phase. Those two words are the only PLL settings
a rebuild at another ``MRG_SYS_CLK_FREQ`` (with the timing target pinned)
changes, so patching them and re-running ``ecppack`` gives the same PLL
configuration a full rebuild at the new clock would have, in about a second
instead of a build. (The rest of a rebuild is not comparable: synthesis and
placement are not reproducible from one build to the next, so no two builds
are byte-identical. Checked 2026-11-16 against real 50 and 100 MHz builds.)

That makes a clock sweep a *true* overclock test: every point runs the same
placement and routing, and only the clock moves. It also means the variants
inherit the original build's timing report -- a variant faster than the
timing target is running past what STA checked, which is the point.

Only rates of the form VCO / n are reachable without moving the VCO, and the
VCO can't move without also moving the control plane, so this deliberately
never touches anything but CLKOS.
"""

import logging
import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# The control-plane clock on CLKOP. Fixed by the firmware (memmap.py's
# CONTROL_CLK_FREQ) in every build; it's how the VCO is recovered below.
CONTROL_CLK_HZ: int = 50_000_000

# Range of user clocks to emit. The ceiling matches the highest clock the
# cloud service accepts for a build; the floor is higher than its 10 MHz only
# to keep the variant count (one ~0.5 MB bitstream each) sensible -- nobody
# sweeps an overclock study down there.
MIN_VARIANT_HZ: int = 20_000_000
MAX_VARIANT_HZ: int = 200_000_000

# CLKOS_DIV is a 7-bit field storing divider - 1.
_MAX_DIVIDER: int = 128

# How far the recovered user clock may sit from the one the build asked for
# before we distrust our reading of the PLL -- LiteX's solver tolerance.
_BUILT_CLOCK_TOLERANCE: float = 0.01

_ECPPACK_TIMEOUT_SECONDS: int = 120

_BUILD_SCRIPT = "build_cloud_fpga_soc.sh"
_CONFIG = "cloud_fpga_soc.config"


class ClockVariantError(Exception):
    """The build's PLL config isn't the shape this module knows how to patch."""


@dataclass(frozen=True)
class ClockVariant:
    """One re-clocked bitstream: the user design at ``hz`` (VCO / ``divider``)."""

    hz: int
    divider: int
    bitstream_path: Path


def _word(config: str, name: str) -> re.Match[str]:
    matches = list(re.finditer(rf"^word: {name} ([01]+)$", config, re.MULTILINE))
    if len(matches) != 1:
        raise ClockVariantError(
            f"expected exactly one {name} word in the PLL config, found {len(matches)}"
        )
    return matches[0]


def pll_dividers(config: str) -> tuple[int, int]:
    """Return the (control, user) output dividers encoded in a ``.config``."""
    return (
        int(_word(config, "CLKOP_DIV").group(1), 2) + 1,
        int(_word(config, "CLKOS_DIV").group(1), 2) + 1,
    )


def patch_user_divider(config: str, divider: int) -> str:
    """Return ``config`` with the user clock's output divider set to ``divider``.

    Rewrites CLKOS_DIV and CLKOS_CPHASE together, as nextpnr emits them (LiteX
    configures zero phase, which the ECP5 encodes as CPHASE == DIV).
    """
    if not 1 <= divider <= _MAX_DIVIDER:
        raise ClockVariantError(f"divider {divider} outside 1..{_MAX_DIVIDER}")
    for name in ("CLKOS_DIV", "CLKOS_CPHASE"):
        match = _word(config, name)
        width = len(match.group(1))
        bits = format(divider - 1, f"0{width}b")
        config = config[: match.start(1)] + bits + config[match.end(1) :]
    return config


def variant_rates(
    vco_hz: int, min_hz: int = MIN_VARIANT_HZ, max_hz: int = MAX_VARIANT_HZ
) -> list[tuple[int, int]]:
    """All (divider, hz) with hz = VCO / divider inside [min_hz, max_hz]."""
    rates = []
    for divider in range(1, _MAX_DIVIDER + 1):
        hz = round(vco_hz / divider)
        if min_hz <= hz <= max_hz:
            rates.append((divider, hz))
    return rates


def _ecppack_argv(gateware_dir: Path, config: Path, bitstream: Path) -> list[str]:
    """LiteX's own ecppack line, re-pointed at a patched config and new output.

    Reusing the generated script's flags (--compress, --bootaddr, ...) keeps
    the variants packed exactly as the original bitstream was. The SVF output
    is dropped; flashing only ever uses the .bit.
    """
    script = (gateware_dir / _BUILD_SCRIPT).read_text()
    line = next(
        (ln for ln in script.splitlines() if ln.strip().startswith("ecppack")), None
    )
    if line is None:
        raise ClockVariantError(f"no ecppack line in {_BUILD_SCRIPT}")

    argv: list[str] = []
    tokens = iter(shlex.split(line))
    for tok in tokens:
        if tok in ("--svf", "--bit"):
            next(tokens, None)  # drop the original output path too
        elif tok.endswith(".config"):
            argv.append(str(config))
        else:
            argv.append(tok)
    if str(config) not in argv:
        raise ClockVariantError(f"no .config input in ecppack line: {line!r}")
    return [*argv, "--bit", str(bitstream)]


def emit_clock_variants(
    gateware_dir: Path,
    out_dir: Path,
    *,
    built_hz: int,
    min_hz: int = MIN_VARIANT_HZ,
    max_hz: int = MAX_VARIANT_HZ,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[ClockVariant]:
    """Pack one bitstream per reachable user clock from a finished build.

    Args:
        gateware_dir: The LiteX gateware directory of a completed build (holds
            the textual ``.config`` and the generated build script).
        out_dir: Where to write the variant bitstreams.
        built_hz: The user clock the build was made at. Used to check that the
            PLL reads the way this module assumes before emitting anything.
        min_hz: Lowest variant to emit.
        max_hz: Highest variant to emit.
        run: ``subprocess.run`` stand-in, for tests.

    Returns:
        The variants, slowest first. The built clock is included (its variant
        is byte-identical to the build's own bitstream).

    Raises:
        ClockVariantError: The config or build script isn't the expected
            shape, the recovered clock disagrees with ``built_hz``, or
            ecppack failed.
    """
    config_path = gateware_dir / _CONFIG
    try:
        config = config_path.read_text()
    except OSError as exc:
        raise ClockVariantError(f"cannot read {config_path}: {exc}") from exc

    control_div, user_div = pll_dividers(config)
    vco_hz = CONTROL_CLK_HZ * control_div
    current_hz = vco_hz / user_div
    if abs(current_hz - built_hz) > built_hz * _BUILT_CLOCK_TOLERANCE:
        raise ClockVariantError(
            f"PLL reads as {current_hz / 1e6:.3f} MHz (VCO {vco_hz / 1e6:.0f} MHz "
            f"/ {user_div}) but the build asked for {built_hz / 1e6:.3f} MHz; "
            "not patching a PLL layout we don't understand"
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    patched = out_dir / "variant.config"
    variants: list[ClockVariant] = []
    rates = sorted(variant_rates(vco_hz, min_hz, max_hz), key=lambda r: r[1])
    for divider, hz in rates:
        bitstream = out_dir / f"{hz}.bit"
        patched.write_text(patch_user_divider(config, divider))
        argv = _ecppack_argv(gateware_dir, patched, bitstream)
        proc = run(
            argv,
            cwd=gateware_dir,
            capture_output=True,
            text=True,
            timeout=_ECPPACK_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0 or not bitstream.exists():
            raise ClockVariantError(
                f"ecppack failed for {hz / 1e6:.3f} MHz: "
                f"{(proc.stdout + proc.stderr)[-1000:]}"
            )
        variants.append(ClockVariant(hz=hz, divider=divider, bitstream_path=bitstream))
    patched.unlink(missing_ok=True)
    logger.info(
        "emitted %d clock variants (VCO %d MHz, built at %.3f MHz)",
        len(variants),
        vco_hz // 1_000_000,
        current_hz / 1e6,
    )
    return variants
