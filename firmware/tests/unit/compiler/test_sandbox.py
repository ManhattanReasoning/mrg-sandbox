"""Unit coverage for run_sandboxed's memory instrumentation.

The point of these is the log line, not the limit: a build killed by RLIMIT_AS
is indistinguishable from any other std::bad_alloc unless the ceiling that was
actually in force got recorded somewhere. See compiler/sandbox.py.

The ceiling itself isn't asserted here -- setting a real RLIMIT_AS needs Linux
(see test_stages_verilog.py's _missing()), so these drive run_sandboxed with a
stubbed subprocess.run instead of enforcing memory for real.
"""

import logging
import subprocess
import sys
from pathlib import Path

import pytest

from cloud_fpga_firmware.compiler import sandbox
from cloud_fpga_firmware.compiler.sandbox import SandboxResult, run_sandboxed


@pytest.fixture
def fake_run(monkeypatch):
    """Replace subprocess.run with a stub, so no child is actually spawned."""

    calls = []

    def _run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(sandbox.subprocess, "run", _run)
    return calls


@pytest.fixture
def rss(monkeypatch):
    """Drive the before/after peak-RSS readings run_sandboxed takes."""

    readings = []

    def _set(*values_mb: int) -> None:
        readings.extend(values_mb)

    monkeypatch.setattr(sandbox, "_child_peak_rss_mb", lambda: readings.pop(0))
    return _set


class TestResultFields:
    def test_records_the_ceiling_that_was_in_force(self, fake_run, rss):
        rss(100, 900)
        result = run_sandboxed(["true"], cwd=Path("."), max_memory_mb=26624)
        assert result.max_memory_mb == 26624
        assert result.peak_rss_mb == 900

    def test_peak_is_exact_when_this_child_set_a_new_high_water(self, fake_run, rss):
        rss(100, 900)
        result = run_sandboxed(["true"], cwd=Path("."))
        assert result.peak_rss_is_exact

    def test_peak_is_inexact_when_an_earlier_child_held_the_mark(self, fake_run, rss):
        # RUSAGE_CHILDREN never falls: a cheap stage after build_gateware reads
        # back gateware's peak, which says nothing about the cheap stage.
        rss(900, 900)
        result = run_sandboxed(["true"], cwd=Path("."))
        assert not result.peak_rss_is_exact
        assert result.peak_rss_mb == 900

    def test_defaults_keep_existing_callers_working(self, fake_run, rss):
        rss(0, 0)
        result = run_sandboxed(["true"], cwd=Path("."))
        assert result.success
        assert result.output == "ok"


class TestLogging:
    def test_logs_ceiling_and_peak(self, fake_run, rss, caplog):
        rss(100, 900)
        with caplog.at_level(logging.INFO, logger=sandbox.__name__):
            run_sandboxed(
                ["true"], cwd=Path("."), max_memory_mb=26624, label="build_gateware"
            )
        line = caplog.text
        assert "build_gateware" in line
        assert "RLIMIT_AS=26624MB" in line
        assert "peak_rss=900MB" in line

    def test_marks_an_inherited_peak_as_an_upper_bound(self, fake_run, rss, caplog):
        rss(900, 900)
        with caplog.at_level(logging.INFO, logger=sandbox.__name__):
            run_sandboxed(["true"], cwd=Path("."), label="compile_firmware")
        assert "peak_rss=<=900MB" in caplog.text

    def test_labels_default_to_the_executable_name(self, fake_run, rss, caplog):
        rss(0, 0)
        with caplog.at_level(logging.INFO, logger=sandbox.__name__):
            run_sandboxed(["/usr/bin/make"], cwd=Path("."))
        assert "make:" in caplog.text

    def test_logs_even_when_the_command_times_out(self, monkeypatch, rss, caplog):
        # The timeout path is exactly when the ceiling matters most -- a build
        # thrashing against RLIMIT_AS can hit the wall clock rather than
        # bad_alloc -- and it returns via an exception, not a SandboxResult.
        def _run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 1)

        monkeypatch.setattr(sandbox.subprocess, "run", _run)
        rss(100, 4096)
        with caplog.at_level(logging.INFO, logger=sandbox.__name__):
            with pytest.raises(subprocess.TimeoutExpired):
                run_sandboxed(["true"], cwd=Path("."), label="build_gateware")
        assert "RLIMIT_AS=4096MB" in caplog.text
        assert "peak_rss=4096MB" in caplog.text


class TestUnits:
    def test_ru_maxrss_is_scaled_per_platform(self):
        # Linux reports KB, macOS bytes. Getting this wrong misreports by 1024x,
        # which is worse than not logging it at all.
        expected = 1024 * 1024 if sys.platform == "darwin" else 1024
        assert sandbox._RU_MAXRSS_PER_MB == expected


class TestSandboxResult:
    def test_output_and_success_unchanged_by_the_new_fields(self):
        result = SandboxResult(returncode=1, stdout="a\n", stderr=" b ")
        assert not result.success
        assert result.output == "a\n b"
        assert result.max_memory_mb == 0
