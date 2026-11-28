"""The design -> bitstream build pipeline for the cloud FPGA SoC.

``run_pipeline`` turns a user design (Amaranth ``.py``, Verilog ``.v`` or a
``.zip`` source bundle) into a flashable bitstream: export the design, generate
the SoC headers, compile the Wishbone-bridge firmware, then synthesize, place,
route and pack the whole SoC. ``python -m cloud_fpga_firmware.compiler`` runs the
same thing as one process (``cli.py``).

This is the exact code the managed cloud builds run, and what ``mrg run
--local`` runs inside this image, so a local build and a cloud build of the
same design go through identical steps. It is stdlib-only: the toolchain
(LiteX, amaranth, yosys, nextpnr) is only ever reached through subprocesses.
``project.py`` (bundle validation) is also usable without any toolchain.
"""

from .clock_variants import ClockVariant, ClockVariantError, emit_clock_variants
from .errors import (
    BuildError,
    BuildTimeoutError,
    DesignExportError,
    FirmwareCompileError,
    GatewareBuildError,
    SoCBuildError,
)
from .pipeline import TIMELINE_LOG_KEY, BuildResult, run_pipeline

__all__ = [
    "BuildError",
    "BuildResult",
    "BuildTimeoutError",
    "ClockVariant",
    "ClockVariantError",
    "DesignExportError",
    "FirmwareCompileError",
    "GatewareBuildError",
    "SoCBuildError",
    "TIMELINE_LOG_KEY",
    "emit_clock_variants",
    "run_pipeline",
]
