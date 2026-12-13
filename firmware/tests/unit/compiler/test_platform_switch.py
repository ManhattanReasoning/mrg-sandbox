"""MRG_PLATFORM: the pipeline on the Etherbone platform (the default) skips
the header and firmware stages (kept on the timeline as "skipped") and builds
the gateware without a ROM image; MRG_PLATFORM=cpu runs all four stages, as
before."""

import pytest

from cloud_fpga_firmware import memmap
from cloud_fpga_firmware.compiler import pipeline, stages
from cloud_fpga_firmware.compiler import timeline as tl
from cloud_fpga_firmware.compiler.errors import SoCBuildError
from cloud_fpga_firmware.compiler.pipeline import TIMELINE_LOG_KEY, run_pipeline
from cloud_fpga_firmware.compiler.sandbox import SandboxResult


@pytest.fixture
def calls(monkeypatch, tmp_path):
    seen: dict[str, tuple] = {}

    def stub(name, result=None):
        def fn(*args, **kwargs):
            seen[name] = (args, kwargs)
            return result

        monkeypatch.setattr(pipeline, name, fn)

    stub("export_design", tmp_path / "user_design.v")
    stub("generate_headers")
    stub("compile_firmware", tmp_path / "firmware_rom.bin")
    stub("build_gateware", tmp_path / "cloud_fpga_soc.bit")
    monkeypatch.setenv("MRG_DISABLE_TOOL_SHIMS", "1")
    return seen


def test_etherbone_is_the_default(calls, tmp_path, monkeypatch):
    monkeypatch.delenv("MRG_PLATFORM", raising=False)
    run_pipeline(tmp_path / "design.v", tmp_path / "work")
    assert set(calls) == {"export_design", "build_gateware"}
    assert calls["build_gateware"][0][1] is None  # no ROM image


def test_defaults_agree():
    assert stages.DEFAULT_PLATFORM == memmap.DEFAULT_PLATFORM == "etherbone"


def test_cpu_is_still_selectable(calls, tmp_path, monkeypatch):
    monkeypatch.setenv("MRG_PLATFORM", "cpu")
    run_pipeline(tmp_path / "design.v", tmp_path / "work")
    assert set(calls) == {
        "export_design",
        "generate_headers",
        "compile_firmware",
        "build_gateware",
    }
    assert calls["build_gateware"][0][1] == tmp_path / "firmware_rom.bin"


def test_etherbone_skips_the_firmware_stages(calls, tmp_path, monkeypatch):
    monkeypatch.setenv("MRG_PLATFORM", "etherbone")
    result = run_pipeline(tmp_path / "design.v", tmp_path / "work")
    assert set(calls) == {"export_design", "build_gateware"}
    assert calls["build_gateware"][0][1] is None  # no ROM image

    events = tl.load_events(tmp_path / "work" / "stage_timeline.jsonl")
    assert [(e.stage, e.event) for e in events] == [
        ("export_design", tl.STARTED),
        ("export_design", tl.FINISHED),
        ("generate_headers", tl.SKIPPED),
        ("compile_firmware", tl.SKIPPED),
        ("build_gateware", tl.STARTED),
        ("build_gateware", tl.FINISHED),
    ]
    text = result.logs[TIMELINE_LOG_KEY]
    for name in ("generate_headers", "compile_firmware"):
        line = next(line for line in text.splitlines() if name in line)
        assert "skipped" in line and "0.0s" in line, line
        assert result.logs[name] == ""
    gw = next(line for line in text.splitlines() if "build_gateware" in line)
    assert gw.rstrip().endswith("ok")


def test_unknown_platform_fails_before_any_stage(calls, tmp_path, monkeypatch):
    monkeypatch.setenv("MRG_PLATFORM", "risc-v")
    with pytest.raises(SoCBuildError, match="risc-v"):
        run_pipeline(tmp_path / "design.v", tmp_path / "work")
    assert calls == {}


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, "etherbone"),
        ("", "etherbone"),
        ("  ", "etherbone"),
        ("cpu", "cpu"),
        ("etherbone", "etherbone"),
        (" Etherbone ", "etherbone"),
    ],
)
def test_platform_parsing_matches_memmap(value, expected):
    env = {} if value is None else {"MRG_PLATFORM": value}
    assert stages.build_platform(env) == expected
    assert memmap.platform_from_env(env) == expected


def test_platform_parsing_rejects_unknown_values():
    for parse in (stages.build_platform, memmap.platform_from_env):
        with pytest.raises(ValueError):
            parse({"MRG_PLATFORM": "vexriscv"})


def _capture_gateware_cmd(monkeypatch, tmp_path, rom_bin):
    seen = {}

    def fake_run(stage, cmd, **kwargs):
        seen["cmd"] = cmd
        (tmp_path / "gateware").mkdir(exist_ok=True)
        (tmp_path / "gateware" / "cloud_fpga_soc.bit").write_bytes(b"\0")
        return SandboxResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(stages, "_run", fake_run)
    stages.build_gateware(tmp_path / "user_design.v", rom_bin, tmp_path)
    return seen["cmd"]


def test_gateware_without_rom_image_drops_rom_init(monkeypatch, tmp_path):
    cmd = _capture_gateware_cmd(monkeypatch, tmp_path, None)
    assert "--rom-init" not in cmd
    assert cmd[cmd.index("--build-dir") + 1] == str(tmp_path)


def test_gateware_with_rom_image_passes_rom_init(monkeypatch, tmp_path):
    cmd = _capture_gateware_cmd(monkeypatch, tmp_path, tmp_path / "rom.bin")
    assert cmd[cmd.index("--rom-init") + 1] == str(tmp_path / "rom.bin")


def test_render_skipped_alone():
    events = [
        tl.StageEvent("export_design", tl.STARTED, 100.0),
        tl.StageEvent("export_design", tl.FINISHED, 102.0),
        tl.StageEvent("compile_firmware", tl.SKIPPED, 102.0, detail="no firmware"),
    ]
    text = tl.render(events, now=103.0)
    line = next(line for line in text.splitlines() if "compile_firmware" in line)
    assert "+2.0s -> " in line and "skipped" in line and "[no firmware]" in line
