"""The design -> bitstream build stages.

Each stage shells out (via run_sandboxed) to the firmware's own build
primitives so this module stays import-light: it never imports LiteX or
amaranth: they are reached only through ``FIRMWARE_PYTHON``.
The firmware package (cloud_fpga_firmware) is the golden truth of what
actually builds for the FPGA; these stages just sequence it with clear
per-stage error attribution.

The subprocesses run under FIRMWARE_PYTHON -- the interpreter that has the
litex-ecp5 toolchain (LiteX, amaranth, migen) and cloud_fpga_firmware
installed. yosys/nextpnr/ecppack/riscv gcc must also be on its PATH. In
the mrg-sandbox image all of that is on ``PATH`` (sandbox/Dockerfile).
"""

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import (
    BuildTimeoutError,
    DesignExportError,
    FirmwareCompileError,
    GatewareBuildError,
    SoCBuildError,
)
from .project import unpack_project
from .sandbox import SandboxResult, run_sandboxed
from .toolshim import shim_env

logger = logging.getLogger(__name__)

# The firmware C sources (firmware/sw in this repo). FIRMWARE_SW_DIR points at
# them (the mrg-sandbox image sets it); the fallback is the source checkout
# this package lives in (firmware/src/cloud_fpga_firmware/compiler -> firmware/sw).
_FIRMWARE_ROOT = Path(__file__).resolve().parents[3]
_FIRMWARE_SW_DIR = Path(os.environ.get("FIRMWARE_SW_DIR", _FIRMWARE_ROOT / "sw"))
# Interpreter with the LiteX toolchain + cloud_fpga_firmware on its path. By
# default the one running this package, which in the image is that one.
_BUILD_PYTHON = os.environ.get("FIRMWARE_PYTHON", sys.executable)
# Budget for each pre-gateware stage (design export, SoC headers, firmware
# compile). Export elaboration grows with design size and is the first to time
# out on large/many-core designs. The build image sets 1800.
_SYNTH_TIMEOUT = int(os.environ.get("BUILD_SYNTH_TIMEOUT_SECONDS", "600"))
# Gateware synthesis/place-and-route is the long, memory-hungry stage. The
# image sets 5400 s / 26624 MB; a per-job timeout overrides the former.
_GATEWARE_TIMEOUT = int(os.environ.get("BUILD_TIMEOUT_SECONDS", "1800"))
_GATEWARE_MAX_MEMORY_MB = int(os.environ.get("BUILD_MAX_MEMORY_MB", "8192"))
# Memory ceiling for the other three stages. Lighter than place-and-route but
# not free: design export and the LiteX SoC elaboration both hold the whole
# design in Python, so this must be tunable with the task size.
_STAGE_MAX_MEMORY_MB = int(os.environ.get("BUILD_STAGE_MAX_MEMORY_MB", "8192"))


#: Env var that turns on the SoC's FPSAT solve-cycle counter
#: (cloud_fpga_firmware.memmap.SOLVE_CYCLE_COUNTER). Off when unset.
SOLVE_CYCLE_COUNTER_ENV = "MRG_SOLVE_CYCLE_COUNTER"

#: Env var choosing the board platform (cloud_fpga_firmware.memmap.PLATFORM):
#: ``etherbone`` (LiteEth hardware UDP/IP + Etherbone, no CPU and no
#: firmware; the default) or ``cpu`` (VexRiscv + lwIP firmware). Read here,
#: not through memmap, to keep this module import-light; the subprocesses
#: inherit it from the environment. Keep the default equal to
#: memmap.DEFAULT_PLATFORM (a test checks).
PLATFORM_ENV = "MRG_PLATFORM"
PLATFORMS = ("cpu", "etherbone")
DEFAULT_PLATFORM = "etherbone"


def build_platform(environ: "dict[str, str] | None" = None) -> str:
    """The platform this build targets, from ``MRG_PLATFORM`` (default etherbone).

    Raises ValueError on an unknown value rather than silently building the
    wrong platform.
    """
    env = os.environ if environ is None else environ
    value = (env.get(PLATFORM_ENV) or "").strip().lower() or DEFAULT_PLATFORM
    if value not in PLATFORMS:
        raise ValueError(
            f"{PLATFORM_ENV}={value!r}: expected one of {', '.join(PLATFORMS)}"
        )
    return value


def _clk_env(
    sys_clk_freq: int | None,
    timing_target_mhz: float | None = None,
    solve_cycle_counter: bool = False,
) -> dict[str, str] | None:
    """Env overrides that re-target the SoC compute clock and PnR timing.

    cloud_fpga_firmware.memmap reads MRG_SYS_CLK_FREQ at import, so setting it
    re-clocks the PLL output. MRG_TIMING_TARGET_MHZ is the separate constraint
    place-and-route optimizes against and timing closure is graded against; the
    build defaults it to the sys clock when unset. Both are forwarded as env
    vars (mirroring how sys_clk_freq already reaches the in-image build) rather
    than CLI flags, so an image that predates them simply ignores the extra
    vars instead of erroring. ``solve_cycle_counter`` sets
    MRG_SOLVE_CYCLE_COUNTER=1, which memmap reads the same way to put the FPSAT
    solve-cycle counter into the SoC wrapper (it changes the SoC, not the
    clock, but rides the same env path for the same reason). Returns None
    when no override is set.
    """
    env: dict[str, str] = {}
    if solve_cycle_counter:
        env[SOLVE_CYCLE_COUNTER_ENV] = "1"
    if sys_clk_freq:
        env["MRG_SYS_CLK_FREQ"] = str(sys_clk_freq)
    if timing_target_mhz:
        env["MRG_TIMING_TARGET_MHZ"] = str(timing_target_mhz)
    return env or None


def _partial_output(exc: subprocess.TimeoutExpired) -> str:
    """Whatever a killed stage had printed before the wall clock ran out.

    ``subprocess.run`` hands back the partial pipes as *bytes* even in text
    mode (a long-standing CPython quirk), so decode defensively. This is the
    difference between a timed-out build whose log is one line and one whose
    log ends with the last thing nextpnr said.
    """

    def _text(value: bytes | str | None) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return value

    return (_text(exc.stdout) + _text(exc.stderr)).strip()


def _run(stage: str, cmd: list[str], *, timeout: int, **kwargs) -> SandboxResult:  # type: ignore[no-untyped-def]
    """``run_sandboxed`` with a timeout turned into a stage-attributed error.

    A stage that blows its budget raises ``BuildTimeoutError`` carrying the
    partial output and the budget that was in force, so the caller
    reports it with the same per-stage attribution as any other failure
    instead of a bare ``TimeoutExpired`` with nothing attached.
    """
    try:
        return run_sandboxed(cmd, timeout=timeout, label=stage, **kwargs)
    except subprocess.TimeoutExpired as exc:
        partial = _partial_output(exc)
        raise BuildTimeoutError(
            stage=stage,
            message=f"{stage} timed out after {timeout} seconds.",
            log=partial,
            timeout_seconds=timeout,
        ) from exc


def export_design(design_path: Path, build_dir: Path, top: str | None = None) -> Path:
    """Export the user's design to user_design.v.

    The language is dispatched by ``design_path``'s extension (see
    ``cloud_fpga_firmware.export.main``). A ``.zip`` source bundle is first
    unpacked into ``build_dir/project`` and its entrypoint exported. The
    top-level module is auto-detected by the Wishbone-port convention either
    way; ``top`` is a Verilog-only disambiguator (ignored for Amaranth), only
    needed when the file has more than one module exposing the required
    contract.

    Args:
        design_path: Path to the user's design (.py, .v or .zip bundle).
        build_dir: Scratch build directory; the .v lands in build_dir/gateware.
        top: Optional Verilog top-module disambiguator.

    Returns:
        Path to the generated user_design.v.

    Raises:
        DesignExportError: If the export fails.
    """
    out_dir = build_dir / "gateware"
    sources, includes = [], []
    export_cwd = build_dir
    project_root = None
    if design_path.suffix == ".zip":
        try:
            design_path, sources, includes = unpack_project(
                design_path, (build_dir / "project").resolve()
            )
            project_root = (build_dir / "project").resolve()
            export_cwd = project_root
            out_dir = out_dir.resolve()
        except (ValueError, OSError) as exc:
            raise DesignExportError("export_design", str(exc)) from exc
    cmd = [
        _BUILD_PYTHON,
        "-m",
        "cloud_fpga_firmware.export",
        "--design",
        str(design_path),
        "--out",
        str(out_dir),
    ]
    if top:
        cmd += ["--top", top]
    if project_root is not None:
        cmd += ["--project-root", str(project_root)]
    if design_path.suffix in (".v", ".sv"):
        for source in sources:
            cmd += ["--source", str(source)]
        for directory in includes:
            cmd += ["--include-dir", str(directory)]
    result = _run(
        "export_design",
        cmd,
        cwd=export_cwd,
        timeout=_SYNTH_TIMEOUT,
        max_memory_mb=_STAGE_MAX_MEMORY_MB,
    )
    if not result.success:
        raise DesignExportError(
            stage="export_design",
            message="Failed to export the user design to Verilog.",
            log=result.output,
        )
    return out_dir / "user_design.v"


def generate_headers(
    user_verilog: Path,
    build_dir: Path,
    sys_clk_freq: int | None = None,
    *,
    solve_cycle_counter: bool = False,
) -> None:
    """Assemble the SoC around the user design and generate CSR headers.

    Runs the LiteX builder in headers-only mode, producing the generated
    headers and software libraries the firmware links against.

    Args:
        user_verilog: Path to user_design.v from export_design.
        build_dir: Scratch build directory passed to the LiteX builder.
        sys_clk_freq: Optional compute-clock override (Hz); see _clk_env.
        solve_cycle_counter: Build the SoC with the FPSAT solve-cycle
            counter (opt-in); see _clk_env. Passed to both SoC stages so the
            headers are generated from the same SoC the gateware builds.

    Raises:
        SoCBuildError: If the LiteX SoC build fails.
    """
    result = _run(
        "generate_headers",
        [
            _BUILD_PYTHON,
            "-m",
            "cloud_fpga_firmware.soc",
            "--user-design",
            str(user_verilog),
            "--headers-only",
            "--build-dir",
            str(build_dir),
        ],
        cwd=build_dir,
        timeout=_SYNTH_TIMEOUT,
        max_memory_mb=_STAGE_MAX_MEMORY_MB,
        extra_env=_clk_env(sys_clk_freq, solve_cycle_counter=solve_cycle_counter),
    )
    if not result.success:
        raise SoCBuildError(
            stage="generate_headers",
            message="LiteX SoC build (CSR header generation) failed.",
            log=result.output,
        )


def compile_firmware(build_dir: Path, fpga_id: int | None = None) -> Path:
    """Cross-compile the Wishbone-bridge firmware into firmware_rom.bin.

    Reads the generated headers from build_dir. The firmware is generic
    (design-independent). With the flash-time identity firmware it reads its
    MAC/IP from the SoC's identity ROM at boot, so every build is the same and
    ``fpga_id`` is not needed (the Makefile accepts and ignores ``FPGA_ID``).
    An older firmware tree bakes ``FPGA_ID`` in as the MAC/IP
    (02:00:00:00:00:(01+id), 192.168.1.(101+id)); it is passed through when
    given, for build images from before that change.

    Args:
        build_dir: Build directory holding the generated headers/libraries.
        fpga_id: Optional legacy build slot id (the firmware's ``FPGA_ID``).

    Returns:
        Path to the produced firmware_rom.bin.

    Raises:
        FirmwareCompileError: If the firmware fails to compile or link.
    """
    # Build in a per-job copy of the firmware sources, not the shared
    # firmware/sw dir. The compile writes object files and firmware_rom.bin
    # next to the sources; building in place there means stale artifacts persist
    # between builds, and -- back when builds shared one machine -- concurrent
    # jobs raced on the same files and produced corrupt firmware. A fresh copy
    # per job makes the stage hermetic, like the other stages that already work
    # in build_dir, and guarantees the firmware is always recompiled.
    fw_dir = build_dir / "firmware_sw"
    shutil.copytree(
        _FIRMWARE_SW_DIR,
        fw_dir,
        ignore=shutil.ignore_patterns("*.o", "*.elf", "*.bin", ".git"),
    )
    argv = ["make", "-C", str(fw_dir), "firmware_rom.bin", f"BUILD_DIR={build_dir}"]
    if fpga_id is not None:
        argv.append(f"FPGA_ID={fpga_id}")
    result = _run(
        "compile_firmware",
        argv,
        cwd=fw_dir,
        timeout=_SYNTH_TIMEOUT,
        max_memory_mb=_STAGE_MAX_MEMORY_MB,
    )
    if not result.success:
        raise FirmwareCompileError(
            stage="compile_firmware",
            message="Wishbone-bridge firmware failed to compile.",
            log=result.output,
        )
    return fw_dir / "firmware_rom.bin"


#: File name of nextpnr's ``--report`` JSON, next to the bitstream.
NEXTPNR_REPORT_NAME = "nextpnr_report.json"


def _report_path(build_dir: Path) -> Path:
    return build_dir / "gateware" / NEXTPNR_REPORT_NAME


def pnr_report_path(build_dir: Path) -> Path | None:
    """nextpnr's report for the build in ``build_dir``, if it wrote one.

    None when the build ran without the tool shims (nothing asked nextpnr for
    a report) or nextpnr did not get that far.
    """
    path = _report_path(build_dir)
    return path if path.is_file() else None


def build_gateware(
    user_verilog: Path,
    rom_bin: Path | None,
    build_dir: Path,
    sys_clk_freq: int | None = None,
    timing_target_mhz: float | None = None,
    *,
    timeout: int | None = None,
    nextpnr_seed: int | None = None,
    nextpnr_placer: str | None = None,
    tool_shim_dir: Path | None = None,
    timeline_path: Path | None = None,
    solve_cycle_counter: bool = False,
) -> Path:
    """Build the gateware with the firmware baked into ROM.

    The LiteX builder runs synthesis (yosys), place-and-route (nextpnr-ecp5),
    and packing (ecppack) internally, producing the flashable bitstream.

    Args:
        user_verilog: Path to user_design.v from export_design.
        rom_bin: Path to firmware_rom.bin from compile_firmware; None on the
            Etherbone platform, which has no firmware.
        build_dir: Scratch build directory; the .bit lands in build_dir/gateware.
        sys_clk_freq: Optional compute-clock override (Hz); see _clk_env. This
            sets the PLL output the SoC runs at.
        timing_target_mhz: Optional PnR timing constraint (MHz); see _clk_env.
            This sets the nextpnr target and closure threshold, defaulting to
            the sys clock when unset.
        timeout: Wall-clock budget for this stage in seconds. None uses
            ``BUILD_TIMEOUT_SECONDS`` from the environment (the image/task
            default); a caller passes a per-build value here.
        nextpnr_seed: Optional nextpnr ``--seed`` override. Applied by the
            tool shim, so it needs ``tool_shim_dir``; ignored otherwise.
        nextpnr_placer: Optional nextpnr ``--placer`` (``heap``/``sa``). Same.
        tool_shim_dir: Directory holding the yosys/nextpnr/ecppack shims
            (``toolshim.install_tool_shims``). When set it is prepended to the
            stage's PATH so each tool is timed on the stage timeline and the
            nextpnr knobs take effect. None runs the toolchain bare.
        timeline_path: Stage timeline file the shims append to.
        solve_cycle_counter: Put the FPSAT solve-cycle counter (register map
            v1 words 10-11) into the SoC wrapper; see _clk_env. Off by default.

    With the tool shims on, nextpnr also writes its ``--report`` JSON to
    ``build_dir/gateware/`` + ``NEXTPNR_REPORT_NAME`` (per-clock achieved
    Fmax against each clock's constraint); see ``pnr_report_path``.

    Returns:
        Path to the final cloud_fpga_soc.bit.

    Raises:
        GatewareBuildError: If the build fails or produces no bitstream.
        BuildTimeoutError: If the stage exceeds ``timeout``.
    """
    budget = _GATEWARE_TIMEOUT if timeout is None else timeout
    extra_env = dict(
        _clk_env(sys_clk_freq, timing_target_mhz, solve_cycle_counter) or {}
    )
    if tool_shim_dir is not None:
        report = _report_path(build_dir)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.unlink(missing_ok=True)  # never pass off a stale report as this build's
        extra_env.update(
            shim_env(
                tool_shim_dir,
                timeline_path,
                parent_stage="build_gateware",
                nextpnr_seed=nextpnr_seed,
                nextpnr_placer=nextpnr_placer,
                nextpnr_report=report,
            )
        )
    elif nextpnr_seed is not None or nextpnr_placer is not None:
        logger.warning(
            "build_gateware: nextpnr overrides (seed=%s, placer=%s) requested "
            "but tool shims are disabled; running with LiteX's defaults",
            nextpnr_seed,
            nextpnr_placer,
        )
    cmd = [
        _BUILD_PYTHON,
        "-m",
        "cloud_fpga_firmware.soc",
        "--user-design",
        str(user_verilog),
    ]
    if rom_bin is not None:
        cmd += ["--rom-init", str(rom_bin)]
    cmd += ["--build-dir", str(build_dir)]
    result = _run(
        "build_gateware",
        cmd,
        cwd=build_dir,
        timeout=budget,
        max_memory_mb=_GATEWARE_MAX_MEMORY_MB,
        extra_env=extra_env or None,
    )
    if not result.success:
        raise GatewareBuildError(
            stage="build_gateware",
            message="Gateware build (synthesis/place-and-route/pack) failed.",
            log=result.output,
        )
    bitstream = build_dir / "gateware" / "cloud_fpga_soc.bit"
    if not bitstream.exists():
        raise GatewareBuildError(
            stage="build_gateware",
            message="Gateware build reported success but produced no bitstream.",
            log=result.output,
        )
    return bitstream
