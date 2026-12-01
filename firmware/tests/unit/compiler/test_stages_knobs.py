"""build_gateware's per-job knobs and the stage-level timeout conversion.

run_sandboxed is stubbed so no toolchain is needed; what is checked is the
environment and timeout the gateware stage hands it, and that a stage killed
on the wall clock comes back as a BuildTimeoutError carrying its partial
output rather than a bare TimeoutExpired with nothing attached.
"""

import os
import subprocess
from pathlib import Path

import pytest

from cloud_fpga_firmware.compiler import stages, toolshim
from cloud_fpga_firmware.compiler import timeline as tl
from cloud_fpga_firmware.compiler.errors import BuildTimeoutError
from cloud_fpga_firmware.compiler.sandbox import SandboxResult


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    """Stub run_sandboxed to succeed and drop a bitstream where the stage looks."""
    calls = []

    def _run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        out = tmp_path / "work" / "gateware"
        out.mkdir(parents=True, exist_ok=True)
        (out / "cloud_fpga_soc.bit").write_bytes(b"\xff")
        return SandboxResult(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(stages, "run_sandboxed", _run)
    return calls


def _gateware(tmp_path, **kwargs) -> Path:
    return stages.build_gateware(
        tmp_path / "user_design.v",
        tmp_path / "firmware_rom.bin",
        tmp_path / "work",
        **kwargs,
    )


class TestTimeout:
    def test_default_comes_from_the_environment_constant(self, sandbox, tmp_path):
        _gateware(tmp_path)
        assert sandbox[0][1]["timeout"] == stages._GATEWARE_TIMEOUT

    def test_a_per_job_timeout_wins(self, sandbox, tmp_path):
        _gateware(tmp_path, timeout=7200)
        assert sandbox[0][1]["timeout"] == 7200

    def test_timeout_becomes_a_stage_error_with_the_partial_output(
        self, monkeypatch, tmp_path
    ):
        def _run(cmd, **kwargs):
            # CPython hands the partial pipes back as bytes even in text mode.
            raise subprocess.TimeoutExpired(
                cmd,
                kwargs["timeout"],
                output=b"Info: Placed 100 cells\nInfo: Routing..\n",
                stderr=b"",
            )

        monkeypatch.setattr(stages, "run_sandboxed", _run)

        with pytest.raises(BuildTimeoutError) as exc_info:
            _gateware(tmp_path, timeout=5400)

        exc = exc_info.value
        assert exc.stage == "build_gateware"
        assert exc.timeout_seconds == 5400
        assert "5400 seconds" in str(exc)
        assert exc.log.endswith("Info: Routing..")

    def test_other_stages_convert_timeouts_too(self, monkeypatch, tmp_path):
        def _run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        monkeypatch.setattr(stages, "run_sandboxed", _run)
        with pytest.raises(BuildTimeoutError) as exc_info:
            stages.export_design(tmp_path / "design.py", tmp_path / "work")
        assert exc_info.value.stage == "export_design"
        assert exc_info.value.log == ""


class TestNextpnrKnobsViaShims:
    def test_shim_dir_leads_path_and_knobs_ride_the_env(self, sandbox, tmp_path):
        shim_dir = tmp_path / "shims"
        timeline = tmp_path / "timeline.jsonl"
        _gateware(
            tmp_path,
            nextpnr_seed=11,
            nextpnr_placer="sa",
            tool_shim_dir=shim_dir,
            timeline_path=timeline,
        )
        env = sandbox[0][1]["extra_env"]
        assert env["PATH"].split(os.pathsep)[0] == str(shim_dir)
        assert env["PATH"].endswith(os.environ.get("PATH", ""))
        assert env[toolshim.SHIM_DIR_ENV] == str(shim_dir)
        assert env[toolshim.PARENT_STAGE_ENV] == "build_gateware"
        assert env[toolshim.SEED_ENV] == "11"
        assert env[toolshim.PLACER_ENV] == "sa"
        assert env[tl.TIMELINE_PATH_ENV] == str(timeline)

    def test_clock_overrides_and_shims_share_the_env(self, sandbox, tmp_path):
        _gateware(
            tmp_path,
            sys_clk_freq=75_000_000,
            timing_target_mhz=87.3,
            tool_shim_dir=tmp_path / "shims",
        )
        env = sandbox[0][1]["extra_env"]
        assert env["MRG_SYS_CLK_FREQ"] == "75000000"
        assert env["MRG_TIMING_TARGET_MHZ"] == "87.3"
        assert env[toolshim.SHIM_DIR_ENV] == str(tmp_path / "shims")

    def test_nextpnr_writes_its_report_next_to_the_bitstream(self, sandbox, tmp_path):
        gateware = tmp_path / "work" / "gateware"
        gateware.mkdir(parents=True)
        stale = gateware / stages.NEXTPNR_REPORT_NAME
        stale.write_text("{}")  # from an earlier run in the same dir
        _gateware(tmp_path, tool_shim_dir=tmp_path / "shims")
        env = sandbox[0][1]["extra_env"]
        assert env[toolshim.REPORT_ENV] == str(stale)
        # Removed before nextpnr ran, so no report means nextpnr made none.
        assert stages.pnr_report_path(tmp_path / "work") is None

    def test_the_report_is_found_once_nextpnr_wrote_it(self, tmp_path):
        assert stages.pnr_report_path(tmp_path) is None
        (tmp_path / "gateware").mkdir()
        (tmp_path / "gateware" / stages.NEXTPNR_REPORT_NAME).write_text("{}")
        assert stages.pnr_report_path(tmp_path) == (
            tmp_path / "gateware" / stages.NEXTPNR_REPORT_NAME
        )

    def test_without_shims_the_env_is_as_before(self, sandbox, tmp_path):
        # Backward compatibility: no knobs, no shim dir -> no extra env at all,
        # exactly what the stage passed before any of this existed.
        _gateware(tmp_path)
        assert sandbox[0][1]["extra_env"] is None

    def test_knobs_without_shims_warn_and_run_bare(self, sandbox, tmp_path, caplog):
        import logging

        with caplog.at_level(logging.WARNING, logger=stages.__name__):
            _gateware(tmp_path, nextpnr_seed=3)
        assert sandbox[0][1]["extra_env"] is None
        assert "tool shims are disabled" in caplog.text


class TestSolveCycleCounter:
    """The opt-in counter rides both SoC stages' env; off, nothing is set."""

    def test_off_by_default(self, sandbox, tmp_path):
        _gateware(tmp_path)
        env = sandbox[0][1]["extra_env"] or {}
        assert stages.SOLVE_CYCLE_COUNTER_ENV not in env

    def test_gateware_stage(self, sandbox, tmp_path):
        _gateware(tmp_path, solve_cycle_counter=True)
        assert sandbox[0][1]["extra_env"][stages.SOLVE_CYCLE_COUNTER_ENV] == "1"

    def test_headers_stage(self, sandbox, tmp_path):
        stages.generate_headers(
            tmp_path / "user_design.v", tmp_path / "work", solve_cycle_counter=True
        )
        assert sandbox[0][1]["extra_env"] == {stages.SOLVE_CYCLE_COUNTER_ENV: "1"}
