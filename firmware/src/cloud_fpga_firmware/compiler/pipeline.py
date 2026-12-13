"""Sequences the four build stages and records the stage timeline."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import timeline as tl
from .clock_variants import design_clock_hz
from .errors import BuildError, BuildTimeoutError, SoCBuildError
from .identity import detect_identity
from .stages import (
    build_gateware,
    build_platform,
    compile_firmware,
    export_design,
    generate_headers,
    pnr_report_path,
)
from .toolshim import install_tool_shims, shims_disabled

logger = logging.getLogger(__name__)

#: Key under which the rendered stage timeline rides along in ``logs``.
TIMELINE_LOG_KEY = "timeline"


@dataclass
class BuildResult:
    """The outcome of a successful build pipeline run."""

    bitstream_path: Path
    logs: dict[str, str] = field(default_factory=dict)
    #: ``identity.FLASH_TIME`` (identity placeholder, patched at flash) or
    #: ``identity.BUILD_TIME`` (``FPGA_ID`` baked in by an older image).
    identity: str = "build-time"
    #: The user-design clock the PLL really produces (Hz), read from the
    #: build's PLL config; None if it couldn't be read. This, not the
    #: requested clock, is ``f_design`` for a cycle count (FPSAT register map
    #: v1, section 9).
    design_clock_hz: float | None = None
    #: nextpnr's ``--report`` JSON for this build (per-clock achieved Fmax and
    #: constraint); None when the tool shims were off.
    pnr_report: Path | None = None
    #: Whether the SoC was built with the FPSAT solve-cycle counter.
    solve_cycle_counter: bool = False


def run_pipeline(
    design_path: Path,
    work_dir: Path,
    fpga_id: int | None = None,
    sys_clk_freq: int | None = None,
    timing_target_mhz: float | None = None,
    top: str | None = None,
    *,
    gateware_timeout: int | None = None,
    nextpnr_seed: int | None = None,
    nextpnr_placer: str | None = None,
    timeline_path: Path | None = None,
    on_event: Callable[[tl.StageEvent], None] | None = None,
    solve_cycle_counter: bool = False,
) -> BuildResult:
    """Run the full design → bitstream pipeline for a user design.

    Executes all four stages in order (on the Etherbone platform, the
    default, the header and firmware stages are recorded as skipped: that
    platform has no CPU; ``MRG_PLATFORM=cpu`` runs all four). Stops and
    raises on the first failure, so the caller always knows exactly which
    stage broke. The input is an Amaranth ``.py``, a plain Verilog ``.v``,
    or a ``.zip`` source bundle, dispatched by ``design_path``'s extension;
    the top-level module is auto-detected by the Wishbone-port convention.

    Every stage is recorded on the stage timeline (``timeline.py``) as it
    starts and ends, and the gateware stage's yosys / nextpnr / ecppack calls
    are timed individually through the tool shims. The rendered timeline is
    returned in ``logs["timeline"]`` on success and attached to the raised
    ``BuildError`` as ``.timeline`` on failure -- including a timeout, which is
    the case it exists for.

    Args:
        design_path: Path to the user's design (.py, .v or .zip bundle).
        work_dir: Scratch directory for all intermediate build artifacts.
        fpga_id: Optional legacy build slot id, passed to the firmware as
            ``FPGA_ID``. Only a build image from before flash-time identity
            uses it (as the MAC/IP); with the SoC identity ROM every build
            carries the same placeholder and this is ignored. Kept third and
            positional for callers that still pass it.
        sys_clk_freq: Optional compute-clock override (Hz). When set, both the
            SoC header generation and the gateware build (PLL output) are
            re-clocked to this frequency; None keeps the 50 MHz firmware default.
        timing_target_mhz: Optional place-and-route timing constraint (MHz),
            independent of the compute clock. When set, it is passed to the
            gateware build as the nextpnr target and closure threshold; None
            lets the build default it to the sys clock.
        top: Optional Verilog top-module disambiguator (ignored for
            Amaranth); only needed when the file has more than one module
            exposing the required Wishbone contract.
        gateware_timeout: Per-job wall-clock budget for the gateware stage
            (seconds). None uses the environment default
            (``BUILD_TIMEOUT_SECONDS``).
        nextpnr_seed: Optional nextpnr ``--seed``; see ``stages.build_gateware``.
        nextpnr_placer: Optional nextpnr ``--placer`` (``heap``/``sa``).
        timeline_path: Where to write the stage timeline. Defaults to
            ``work_dir / "stage_timeline.jsonl"``.
        on_event: Optional hook called with each pipeline-level stage event
            as it is recorded (the tool-level events from the shims land only
            in the file; a caller that wants them live tails it).
        solve_cycle_counter: Build the SoC with the FPSAT solve-cycle counter
            (register map v1, words 10-11, answered by the SoC wrapper). Off
            by default, so every word is forwarded to the design unchanged.

    Returns:
        A BuildResult with the path to the final bitstream and per-stage logs,
        including the rendered stage timeline under ``logs["timeline"]``.

    Raises:
        BuildError: Subclass indicating which stage failed and its log output,
            with the stage timeline so far on ``.timeline``.
    """
    logs: dict[str, str] = {}
    timeline_file = timeline_path or (work_dir / "stage_timeline.jsonl")
    work_dir.mkdir(parents=True, exist_ok=True)

    shim_dir: Path | None = None
    if shims_disabled():
        logger.warning("tool shims disabled by env; toolchain tools will not be timed")
    else:
        shim_dir = install_tool_shims(work_dir / "toolshims")

    def _record(stage: str, event: str, detail: str | None = None) -> None:
        ev = tl.record_event(timeline_file, stage, event, detail=detail)
        if on_event is not None:
            try:
                on_event(ev)
            except Exception:  # noqa: BLE001 -- a progress hook must never fail a build
                logger.exception("stage event hook failed for %s %s", stage, event)

    def _render() -> str:
        return tl.render(tl.load_events(timeline_file), now=time.time())

    def run_stage(name: str, fn, *args, **kwargs):  # type: ignore[no-untyped-def]
        """Run one stage, recording it on the timeline and attaching the
        rendered timeline to any BuildError it raises."""
        _record(name, tl.STARTED)
        try:
            result = fn(*args, **kwargs)
        except BuildTimeoutError as exc:
            _record(name, tl.TIMED_OUT, detail=f"budget {exc.timeout_seconds}s")
            logs[name] = exc.log
            exc.timeline = _render()  # type: ignore[attr-defined]
            raise
        except BuildError as exc:
            _record(name, tl.FAILED)
            logs[name] = exc.log
            exc.timeline = _render()  # type: ignore[attr-defined]
            raise
        _record(name, tl.FINISHED)
        logs[name] = ""
        return result

    # MRG_PLATFORM (default etherbone); a bad value fails here, before any stage.
    try:
        platform = build_platform()
    except ValueError as exc:
        raise SoCBuildError(stage="platform", message=str(exc)) from exc

    user_verilog = run_stage("export_design", export_design, design_path, work_dir, top)
    rom_bin: Path | None
    if platform == "etherbone":
        # No CPU, so no CSR headers and no firmware: both stages stay on
        # the timeline, marked skipped, and the gateware has no ROM image.
        for name in ("generate_headers", "compile_firmware"):
            _record(name, tl.SKIPPED, detail="etherbone platform: no firmware")
            logs[name] = ""
        rom_bin = None
    else:
        run_stage(
            "generate_headers",
            generate_headers,
            user_verilog,
            work_dir,
            sys_clk_freq,
            solve_cycle_counter=solve_cycle_counter,
        )
        rom_bin = run_stage("compile_firmware", compile_firmware, work_dir, fpga_id)
    bitstream = run_stage(
        "build_gateware",
        build_gateware,
        user_verilog,
        rom_bin,
        work_dir,
        sys_clk_freq,
        timing_target_mhz,
        timeout=gateware_timeout,
        nextpnr_seed=nextpnr_seed,
        nextpnr_placer=nextpnr_placer,
        tool_shim_dir=shim_dir,
        timeline_path=timeline_file,
        solve_cycle_counter=solve_cycle_counter,
    )

    try:
        identity = detect_identity(work_dir)
    except BuildError as exc:
        exc.timeline = _render()  # type: ignore[attr-defined]
        raise
    logs[TIMELINE_LOG_KEY] = _render()
    return BuildResult(
        bitstream_path=bitstream,
        logs=logs,
        identity=identity,
        design_clock_hz=design_clock_hz(bitstream.parent),
        pnr_report=pnr_report_path(work_dir),
        solve_cycle_counter=solve_cycle_counter,
    )
