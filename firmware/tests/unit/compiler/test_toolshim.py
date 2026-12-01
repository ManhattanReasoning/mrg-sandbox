"""The yosys / nextpnr-ecp5 / ecppack PATH shims (compiler/toolshim.py).

Two things are load-bearing: the argument rewrite for nextpnr (a duplicated
``--seed`` is a hard error in nextpnr, not last-one-wins) and resolving the
*real* tool past the shim directory (getting that wrong is a shim exec'ing
itself forever). The end-to-end case runs the generated shim script for real
against a fake ``nextpnr-ecp5`` that records what it was called with.
"""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from cloud_fpga_firmware.compiler import timeline as tl
from cloud_fpga_firmware.compiler import toolshim
from cloud_fpga_firmware.compiler.toolshim import (
    SHIMMED_TOOLS,
    apply_nextpnr_overrides,
    install_tool_shims,
    resolve_real_tool,
    shim_env,
)

# What LiteX's trellis flow emits for the ECP5-85 (litex/build/nextpnr_wrapper.py).
_LITEX_ARGS = [
    "--json",
    "cloud_fpga_soc.json",
    "--lpf",
    "cloud_fpga_soc.lpf",
    "--textcfg",
    "cloud_fpga_soc.config",
    "--85k",
    "--package",
    "CABGA381",
    "--speed",
    "6",
    "--timing-allow-fail",
    "--seed",
    "1",
]


class TestApplyNextpnrOverrides:
    def test_no_overrides_leaves_the_command_untouched(self):
        assert apply_nextpnr_overrides(_LITEX_ARGS) == _LITEX_ARGS

    def test_seed_replaces_the_litex_seed_rather_than_duplicating_it(self):
        out = apply_nextpnr_overrides(_LITEX_ARGS, seed=7)
        assert out.count("--seed") == 1
        assert out[out.index("--seed") + 1] == "7"
        # Everything else survives, in order.
        assert out[: len(_LITEX_ARGS) - 2] == _LITEX_ARGS[:-2]

    def test_seed_in_equals_form_is_replaced_too(self):
        out = apply_nextpnr_overrides(["--json", "x.json", "--seed=1"], seed=3)
        assert out == ["--json", "x.json", "--seed", "3"]

    def test_placer_is_appended_when_litex_emitted_none(self):
        out = apply_nextpnr_overrides(_LITEX_ARGS, placer="sa")
        assert out[-2:] == ["--placer", "sa"]
        assert out.count("--seed") == 1  # the seed was not disturbed

    def test_an_existing_placer_is_replaced(self):
        out = apply_nextpnr_overrides(["--placer", "heap", "--json", "x"], placer="sa")
        assert out == ["--json", "x", "--placer", "sa"]

    def test_seed_zero_is_a_real_override(self):
        # 0 is falsy; it must still count as "requested".
        out = apply_nextpnr_overrides(["--seed", "1"], seed=0)
        assert out == ["--seed", "0"]

    def test_report_is_requested_once(self):
        out = apply_nextpnr_overrides(
            ["--json", "x", "--report", "old.json"], report="/b/gateware/r.json"
        )
        assert out.count("--report") == 1
        assert out[out.index("--report") + 1] == "/b/gateware/r.json"
        assert "old.json" not in out

    def test_no_report_leaves_the_args_alone(self):
        assert apply_nextpnr_overrides(_LITEX_ARGS, report=None) == _LITEX_ARGS


class TestResolveRealTool:
    def test_skips_the_shim_directory(self, tmp_path):
        shim_dir = install_tool_shims(tmp_path / "shims")
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        real = real_dir / "yosys"
        real.write_text("#!/bin/sh\nexit 0\n")
        real.chmod(0o755)

        path = os.pathsep.join([str(shim_dir), str(real_dir)])
        assert resolve_real_tool("yosys", str(shim_dir), path=path) == str(real)

    def test_skips_the_shim_directory_spelled_differently(self, tmp_path):
        # A symlink or relative spelling of the shim dir is still the shim dir.
        shim_dir = install_tool_shims(tmp_path / "shims")
        alias = tmp_path / "alias"
        alias.symlink_to(shim_dir)
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        (real_dir / "ecppack").write_text("#!/bin/sh\nexit 0\n")
        (real_dir / "ecppack").chmod(0o755)

        path = os.pathsep.join([str(alias), str(real_dir)])
        assert resolve_real_tool("ecppack", str(shim_dir), path=path) == str(
            real_dir / "ecppack"
        )

    def test_none_when_only_the_shim_exists(self, tmp_path):
        shim_dir = install_tool_shims(tmp_path / "shims")
        assert resolve_real_tool("yosys", str(shim_dir), path=str(shim_dir)) is None


class TestInstallToolShims:
    def test_writes_an_executable_per_tool(self, tmp_path):
        shim_dir = install_tool_shims(tmp_path / "shims", python="/opt/py")
        for tool in SHIMMED_TOOLS:
            script = shim_dir / tool
            assert script.exists()
            assert script.stat().st_mode & stat.S_IXUSR
            text = script.read_text()
            assert text.startswith("#!/bin/sh")
            assert (
                "/opt/py -m cloud_fpga_firmware.compiler.toolshim " + tool in text
            )

    def test_shims_run_under_the_pipelines_own_interpreter(self, tmp_path):
        # The shim must import this module, so it runs under the pipeline's
        # own interpreter by default.
        shim_dir = install_tool_shims(tmp_path / "shims")
        assert sys.executable in (shim_dir / "nextpnr-ecp5").read_text()


class TestShimEnv:
    def test_prepends_the_shim_dir_and_carries_the_knobs(self, tmp_path):
        env = shim_env(
            tmp_path / "shims",
            tmp_path / "timeline.jsonl",
            parent_stage="build_gateware",
            nextpnr_seed=5,
            nextpnr_placer="sa",
            base_path="/opt/venv/bin:/usr/bin",
        )
        assert env["PATH"] == f"{tmp_path / 'shims'}{os.pathsep}/opt/venv/bin:/usr/bin"
        assert env[toolshim.SHIM_DIR_ENV] == str(tmp_path / "shims")
        assert env[tl.TIMELINE_PATH_ENV] == str(tmp_path / "timeline.jsonl")
        assert env[toolshim.PARENT_STAGE_ENV] == "build_gateware"
        assert env[toolshim.SEED_ENV] == "5"
        assert env[toolshim.PLACER_ENV] == "sa"

    def test_carries_the_report_path(self, tmp_path):
        env = shim_env(
            tmp_path / "shims",
            None,
            parent_stage="build_gateware",
            nextpnr_report=tmp_path / "r.json",
        )
        assert env[toolshim.REPORT_ENV] == str(tmp_path / "r.json")

    def test_omitted_knobs_are_absent_not_empty(self, tmp_path):
        env = shim_env(tmp_path / "shims", None, parent_stage="build_gateware")
        assert toolshim.SEED_ENV not in env
        assert toolshim.PLACER_ENV not in env
        assert tl.TIMELINE_PATH_ENV not in env
        assert toolshim.REPORT_ENV not in env


@pytest.fixture
def fake_toolchain(tmp_path):
    """A directory with a fake nextpnr-ecp5 that records its argv and exits
    with the code in FAKE_EXIT (default 0)."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    record = tmp_path / "argv.json"
    fake = real_dir / "nextpnr-ecp5"
    fake.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {record}\n"
        "echo 'Info: fake nextpnr ran'\n"
        'exit "${FAKE_EXIT:-0}"\n'
    )
    fake.chmod(0o755)
    return real_dir, record


def _run_shim(shim_dir: Path, real_dir: Path, args: list[str], **extra_env):
    env = {
        **os.environ,
        **shim_env(
            shim_dir, None, parent_stage="build_gateware", base_path=str(real_dir)
        ),
        **extra_env,
    }
    return subprocess.run(
        [str(shim_dir / "nextpnr-ecp5"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


class TestShimEndToEnd:
    def test_runs_the_real_tool_with_the_seed_applied(self, tmp_path, fake_toolchain):
        real_dir, record = fake_toolchain
        shim_dir = install_tool_shims(tmp_path / "shims")
        timeline = tmp_path / "timeline.jsonl"

        result = _run_shim(
            shim_dir,
            real_dir,
            _LITEX_ARGS,
            **{tl.TIMELINE_PATH_ENV: str(timeline), toolshim.SEED_ENV: "9"},
        )

        assert result.returncode == 0, result.stderr
        argv = record.read_text().split("\n")
        assert argv.count("--seed") == 1
        assert argv[argv.index("--seed") + 1] == "9"
        # The tool's own output passes straight through to the captured build log.
        assert "Info: fake nextpnr ran" in result.stdout

    def test_asks_nextpnr_for_its_report(self, tmp_path, fake_toolchain):
        real_dir, record = fake_toolchain
        shim_dir = install_tool_shims(tmp_path / "shims")
        report = tmp_path / "gateware" / "nextpnr_report.json"

        result = _run_shim(
            shim_dir, real_dir, _LITEX_ARGS, **{toolshim.REPORT_ENV: str(report)}
        )

        assert result.returncode == 0, result.stderr
        argv = record.read_text().split("\n")
        assert argv[argv.index("--report") + 1] == str(report)

    def test_records_start_and_finish_on_the_timeline(self, tmp_path, fake_toolchain):
        real_dir, _ = fake_toolchain
        shim_dir = install_tool_shims(tmp_path / "shims")
        timeline = tmp_path / "timeline.jsonl"

        _run_shim(
            shim_dir,
            real_dir,
            _LITEX_ARGS,
            **{tl.TIMELINE_PATH_ENV: str(timeline), toolshim.PLACER_ENV: "sa"},
        )

        events = tl.load_events(timeline)
        assert [(e.stage, e.event) for e in events] == [
            ("build_gateware/nextpnr-ecp5", tl.STARTED),
            ("build_gateware/nextpnr-ecp5", tl.FINISHED),
        ]
        assert events[0].detail == "placer=sa"
        assert events[1].at >= events[0].at

    def test_propagates_a_nonzero_exit_code(self, tmp_path, fake_toolchain):
        # LiteX's generated script is `set -e`; the shim must not hide a failure.
        real_dir, _ = fake_toolchain
        shim_dir = install_tool_shims(tmp_path / "shims")
        timeline = tmp_path / "timeline.jsonl"

        result = _run_shim(
            shim_dir,
            real_dir,
            _LITEX_ARGS,
            FAKE_EXIT="3",
            **{tl.TIMELINE_PATH_ENV: str(timeline)},
        )

        assert result.returncode == 3
        events = tl.load_events(timeline)
        assert events[-1].event == tl.FAILED
        assert events[-1].detail == "exit 3"

    def test_a_missing_real_tool_is_127_not_a_recursion(self, tmp_path):
        shim_dir = install_tool_shims(tmp_path / "shims")
        empty = tmp_path / "empty"
        empty.mkdir()
        result = _run_shim(shim_dir, empty, ["--json", "x"])
        assert result.returncode == 127
        assert "not found" in result.stderr

    def test_timeline_lines_are_well_formed_json(self, tmp_path, fake_toolchain):
        real_dir, _ = fake_toolchain
        shim_dir = install_tool_shims(tmp_path / "shims")
        timeline = tmp_path / "timeline.jsonl"
        _run_shim(shim_dir, real_dir, [], **{tl.TIMELINE_PATH_ENV: str(timeline)})
        for line in timeline.read_text().splitlines():
            json.loads(line)
