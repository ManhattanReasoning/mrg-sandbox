"""run_pipeline's stage timing, driven with stub stages.

The four stage functions are replaced with stubs that take a measurable
amount of time or raise, and the rendered timeline the pipeline attaches to
its result (success) or to the raised BuildError (failure, timeout) is checked
for the thing the issue asked for: which stage, and for how long.
"""

import time

import pytest

from cloud_fpga_firmware.compiler import pipeline
from cloud_fpga_firmware.compiler import timeline as tl
from cloud_fpga_firmware.compiler.errors import (
    BuildTimeoutError,
    GatewareBuildError,
)
from cloud_fpga_firmware.compiler.pipeline import TIMELINE_LOG_KEY, run_pipeline


@pytest.fixture
def stages(monkeypatch, tmp_path):
    """Stub all four stages; returns the dict of (name -> recorded kwargs).

    Runs the CPU platform, the one with all four stages; the Etherbone
    default, which skips two of them, is test_platform_switch.py's.
    """
    monkeypatch.setenv("MRG_PLATFORM", "cpu")
    seen: dict[str, dict] = {}

    def _stub(name, result=None, raises=None, sleep=0.0):
        def fn(*args, **kwargs):
            seen[name] = kwargs
            if sleep:
                time.sleep(sleep)
            if raises is not None:
                raise raises
            return result

        monkeypatch.setattr(pipeline, name, fn)

    _stub("export_design", result=tmp_path / "user_design.v")
    _stub("generate_headers")
    _stub("compile_firmware", result=tmp_path / "firmware_rom.bin")
    _stub("build_gateware", result=tmp_path / "cloud_fpga_soc.bit", sleep=0.05)
    return seen, _stub


class TestSuccess:
    def test_timeline_lists_every_stage_with_a_duration(self, stages, tmp_path):
        result = run_pipeline(tmp_path / "design.py", tmp_path / "work")

        text = result.logs[TIMELINE_LOG_KEY]
        for name in (
            "export_design",
            "generate_headers",
            "compile_firmware",
            "build_gateware",
        ):
            line = next(line for line in text.splitlines() if name in line)
            assert line.rstrip().endswith("ok"), line
        gateware = next(line for line in text.splitlines() if "build_gateware" in line)
        # The stub slept 50 ms; the duration column must reflect real elapsed time.
        assert "0.0s  ok" not in gateware

    def test_timeline_file_is_written_in_the_work_dir(self, stages, tmp_path):
        run_pipeline(tmp_path / "design.py", tmp_path / "work")
        events = tl.load_events(tmp_path / "work" / "stage_timeline.jsonl")
        assert [e.event for e in events] == [tl.STARTED, tl.FINISHED] * 4

    def test_other_stage_logs_are_still_empty_on_success(self, stages, tmp_path):
        # Existing contract: a stage that passed contributes no log text.
        result = run_pipeline(tmp_path / "design.py", tmp_path / "work")
        assert result.logs["build_gateware"] == ""

    def test_result_reports_the_counter_and_the_achieved_clock(
        self, stages, tmp_path
    ):
        result = run_pipeline(
            tmp_path / "design.py", tmp_path / "work", solve_cycle_counter=True
        )
        assert result.solve_cycle_counter is True
        # The stub build wrote no PLL config, so the clock is unknown.
        assert result.design_clock_hz is None

    def test_solve_cycle_counter_reaches_both_soc_stages(self, stages, tmp_path):
        seen, _ = stages
        run_pipeline(tmp_path / "design.py", tmp_path / "work")
        assert seen["generate_headers"]["solve_cycle_counter"] is False
        assert seen["build_gateware"]["solve_cycle_counter"] is False
        run_pipeline(
            tmp_path / "design.py", tmp_path / "work2", solve_cycle_counter=True
        )
        assert seen["generate_headers"]["solve_cycle_counter"] is True
        assert seen["build_gateware"]["solve_cycle_counter"] is True

    def test_gateware_knobs_and_shims_reach_the_stage(self, stages, tmp_path):
        seen, _ = stages
        run_pipeline(
            tmp_path / "design.py",
            tmp_path / "work",
            gateware_timeout=7200,
            nextpnr_seed=5,
            nextpnr_placer="sa",
        )
        kw = seen["build_gateware"]
        assert kw["timeout"] == 7200
        assert kw["nextpnr_seed"] == 5
        assert kw["nextpnr_placer"] == "sa"
        assert kw["tool_shim_dir"] == tmp_path / "work" / "toolshims"
        assert (kw["tool_shim_dir"] / "nextpnr-ecp5").exists()
        assert kw["timeline_path"] == tmp_path / "work" / "stage_timeline.jsonl"

    def test_shims_can_be_disabled_by_env(self, stages, tmp_path, monkeypatch):
        seen, _ = stages
        monkeypatch.setenv("MRG_DISABLE_TOOL_SHIMS", "1")
        run_pipeline(tmp_path / "design.py", tmp_path / "work")
        assert seen["build_gateware"]["tool_shim_dir"] is None

    def test_on_event_hook_sees_pipeline_stage_events(self, stages, tmp_path):
        got = []
        run_pipeline(tmp_path / "design.py", tmp_path / "work", on_event=got.append)
        assert (got[0].stage, got[0].event) == ("export_design", tl.STARTED)
        assert (got[-1].stage, got[-1].event) == ("build_gateware", tl.FINISHED)

    def test_a_failing_hook_does_not_fail_the_build(self, stages, tmp_path):
        def boom(_ev):
            raise RuntimeError("hook broke")

        result = run_pipeline(tmp_path / "design.py", tmp_path / "work", on_event=boom)
        assert result.bitstream_path.name == "cloud_fpga_soc.bit"


class TestFailure:
    def test_timeout_attaches_the_timeline_naming_the_stage(self, stages, tmp_path):
        _, stub = stages
        stub(
            "build_gateware",
            raises=BuildTimeoutError(
                "build_gateware",
                "timed out",
                log="Info: routing...",
                timeout_seconds=5400,
            ),
        )

        with pytest.raises(BuildTimeoutError) as exc_info:
            run_pipeline(tmp_path / "design.py", tmp_path / "work")

        exc = exc_info.value
        assert exc.log == "Info: routing..."  # the partial output survives
        gateware = next(
            line for line in exc.timeline.splitlines() if "build_gateware" in line
        )
        assert "TIMED OUT" in gateware
        assert "budget 5400s" in gateware
        # The stages before it are there too, each finished.
        assert "compile_firmware" in exc.timeline

    def test_an_ordinary_failure_attaches_the_timeline(self, stages, tmp_path):
        _, stub = stages
        stub(
            "build_gateware",
            raises=GatewareBuildError("build_gateware", "yosys crashed", "err"),
        )
        with pytest.raises(GatewareBuildError) as exc_info:
            run_pipeline(tmp_path / "design.py", tmp_path / "work")
        assert "FAILED" in exc_info.value.timeline

    def test_later_stages_never_appear_after_a_failure(self, stages, tmp_path):
        _, stub = stages
        stub(
            "generate_headers",
            raises=GatewareBuildError("generate_headers", "no", "err"),
        )
        with pytest.raises(GatewareBuildError) as exc_info:
            run_pipeline(tmp_path / "design.py", tmp_path / "work")
        assert "compile_firmware" not in exc_info.value.timeline
        assert "build_gateware" not in exc_info.value.timeline
