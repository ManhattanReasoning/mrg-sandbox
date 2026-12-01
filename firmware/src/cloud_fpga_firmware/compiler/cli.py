"""``python -m cloud_fpga_firmware.compiler``: one build, as one process.

Everything that touches the user's design -- unpacking a bundle, elaborating
an Amaranth/migen design (which *executes* the user's Python), LiteX, yosys,
nextpnr, the firmware compile, and re-packing the clock variants from files
the build wrote -- runs inside this process and its children. That makes it
the unit a caller confines: the managed cloud build service starts it as an
unprivileged user with nothing secret in its environment, so the design
cannot reach anything the caller holds.

The contract with the caller is files, not return values:

- every output lands under ``build_dir`` (the only directory this process
  should be able to write);
- the stage timeline is appended to ``timeline_path``;
- one JSON document is written to ``--result`` describing the outcome.

The caller treats that JSON, and every file it names, as untrusted input: the
design ran in this process and could have rewritten any of it.

Exit status is 0 whenever a result was written, including for a design that
failed to build (that is a normal outcome, reported in the JSON). Non-zero
means this process itself broke.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from . import timeline as tl
from .clock_variants import ClockVariantError, emit_clock_variants
from .errors import BuildError
from .pipeline import TIMELINE_LOG_KEY, run_pipeline

#: Bumped when the result document changes shape.
RESULT_VERSION = 1

#: Where the clock variants are packed, relative to ``build_dir``.
VARIANTS_SUBDIR = "variants"


def _timeline(timeline_path: Path) -> str:
    events = tl.load_events(timeline_path)
    return tl.render(events, now=time.time()) if events else ""


def _relative(path: Path, build_dir: Path) -> str:
    """``path`` relative to ``build_dir``; the caller resolves it beneath that."""
    return str(Path(os.path.abspath(path)).relative_to(os.path.abspath(build_dir)))


def build(
    design_path: Path,
    build_dir: Path,
    timeline_path: Path,
    *,
    fpga_id: int | None = None,
    sys_clk_freq: int | None = None,
    timing_target_mhz: float | None = None,
    top: str | None = None,
    gateware_timeout: int | None = None,
    nextpnr_seed: int | None = None,
    nextpnr_placer: str | None = None,
    built_hz: int | None = None,
    solve_cycle_counter: bool = False,
) -> dict:
    """Build ``design_path`` and pack its clock variants; return the result document.

    Never raises for a build problem: a design that does not compile is the
    expected output of a build server. ``built_hz`` enables the clock
    variants (the user clock the build is made at); None skips them.
    """
    try:
        result = run_pipeline(
            design_path,
            build_dir,
            fpga_id,
            sys_clk_freq,
            timing_target_mhz,
            top,
            gateware_timeout=gateware_timeout,
            nextpnr_seed=nextpnr_seed,
            nextpnr_placer=nextpnr_placer,
            timeline_path=timeline_path,
            solve_cycle_counter=solve_cycle_counter,
        )
    except BuildError as exc:
        # The stage that failed owns the log; the pipeline stopped there.
        logs = {exc.stage: exc.log}
        if timeline := (exc.timeline or _timeline(timeline_path)):
            logs[TIMELINE_LOG_KEY] = timeline
        return {
            "version": RESULT_VERSION,
            "status": "failed",
            "logs": logs,
            "error": str(exc),
        }
    except subprocess.TimeoutExpired as exc:
        # Stages convert their own timeouts to BuildTimeoutError; this is the
        # safety net for anything that still lets one through.
        logs = {}
        if timeline := _timeline(timeline_path):
            logs[TIMELINE_LOG_KEY] = timeline
        return {
            "version": RESULT_VERSION,
            "status": "failed",
            "logs": logs,
            "error": f"build timed out: {exc}",
        }

    variants: dict[str, str] = {}
    note = ""
    if built_hz is not None:
        try:
            for variant in emit_clock_variants(
                result.bitstream_path.parent,
                build_dir / VARIANTS_SUBDIR,
                built_hz=built_hz,
            ):
                variants[str(variant.hz)] = _relative(variant.bitstream_path, build_dir)
        except (ClockVariantError, OSError, subprocess.TimeoutExpired) as exc:
            # Best effort: the build itself succeeded. A problem here costs
            # only the variants (no re-clocked variants are offered for this build).
            variants = {}
            note = f"clock variants unavailable: {exc}\n"
        else:
            rates = ", ".join(f"{int(hz) / 1e6:g}" for hz in variants)
            note = f"{len(variants)} clock variants (MHz): {rates}\n"

    return {
        "version": RESULT_VERSION,
        "status": "succeeded",
        "bitstream": _relative(result.bitstream_path, build_dir),
        "logs": result.logs,
        "identity": result.identity,
        "clock_variants": variants,
        "clock_variants_note": note,
        # Achieved (not requested) user clock of the build itself, in Hz; the
        # variants' keys are their achieved clocks too. Added fields only, so
        # RESULT_VERSION is unchanged: a runner that ignores them still works.
        "design_clock_hz": result.design_clock_hz,
        "solve_cycle_counter": result.solve_cycle_counter,
        # nextpnr's --report JSON (achieved Fmax per clock), relative to the
        # build dir like "bitstream"; None when the build made none.
        "pnr_report": (
            _relative(result.pnr_report, build_dir) if result.pnr_report else None
        ),
        "error": None,
    }


def write_result(path: Path, document: dict) -> None:
    """Write ``document`` to ``path`` via a sibling temp file and a rename."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(document), encoding="utf-8")
    os.replace(tmp, path)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m cloud_fpga_firmware.compiler")
    p.add_argument("--design", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--timeline", type=Path, required=True)
    p.add_argument("--result", type=Path, required=True)
    p.add_argument("--fpga-id", type=int)
    p.add_argument("--sys-clk-freq", type=int)
    p.add_argument("--timing-target-mhz", type=float)
    p.add_argument("--top")
    p.add_argument("--gateware-timeout", type=int)
    p.add_argument("--nextpnr-seed", type=int)
    p.add_argument("--nextpnr-placer")
    p.add_argument(
        "--built-hz",
        type=int,
        help="user clock the build is made at; enables clock variants",
    )
    p.add_argument(
        "--solve-cycle-counter",
        action="store_true",
        help="build the SoC with the FPSAT solve-cycle counter (words 10-11 "
        "answered by the SoC wrapper); also on when MRG_SOLVE_CYCLE_COUNTER=1",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # The stages log their memory ceilings and peaks at INFO (sandbox.py);
    # in the build task this process's stderr is the task log.
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    document = build(
        args.design,
        args.build_dir,
        args.timeline,
        fpga_id=args.fpga_id,
        sys_clk_freq=args.sys_clk_freq,
        timing_target_mhz=args.timing_target_mhz,
        top=args.top,
        gateware_timeout=args.gateware_timeout,
        nextpnr_seed=args.nextpnr_seed,
        nextpnr_placer=args.nextpnr_placer,
        built_hz=args.built_hz,
        solve_cycle_counter=args.solve_cycle_counter,
    )
    write_result(args.result, document)
    return 0


if __name__ == "__main__":
    sys.exit(main())
