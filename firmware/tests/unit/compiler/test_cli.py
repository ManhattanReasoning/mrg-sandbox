"""``python -m cloud_fpga_firmware.compiler``: one build as one process.

The caller confines this process and treats its result as untrusted, so the
contract is narrow: a result document is always written (a design that fails
to build is a normal outcome, exit 0), and every output it names is relative
to the build directory.
"""

import json
from unittest.mock import MagicMock

from cloud_fpga_firmware.compiler import cli
from cloud_fpga_firmware.compiler.clock_variants import ClockVariant, ClockVariantError
from cloud_fpga_firmware.compiler.errors import DesignExportError
from cloud_fpga_firmware.compiler.pipeline import BuildResult


def _args(tmp_path, *extra):
    build = tmp_path / "build"
    build.mkdir()
    return build, [
        "--design", str(tmp_path / "d.py"),
        "--build-dir", str(build),
        "--timeline", str(tmp_path / "t.jsonl"),
        "--result", str(build / "result.json"),
        *extra,
    ]  # fmt: skip


def _bit(build):
    bit = build / "gateware" / "cloud_fpga_soc.bit"
    bit.parent.mkdir()
    bit.write_bytes(b"\xff")
    return bit


def test_a_failed_build_still_writes_a_result_and_exits_zero(tmp_path, monkeypatch):
    build, args = _args(tmp_path)
    monkeypatch.setattr(
        cli,
        "run_pipeline",
        MagicMock(side_effect=DesignExportError("export_design", "boom", "trace")),
    )
    assert cli.main(args) == 0
    doc = json.loads((build / "result.json").read_text())
    assert doc["status"] == "failed"
    assert doc["error"] == "boom"
    assert doc["logs"]["export_design"] == "trace"


def test_success_names_outputs_relative_to_the_build_dir(tmp_path, monkeypatch):
    build, args = _args(tmp_path)
    bit = _bit(build)
    monkeypatch.setattr(
        cli,
        "run_pipeline",
        MagicMock(
            return_value=BuildResult(bitstream_path=bit, logs={}, identity="flash-time")
        ),
    )
    assert cli.main(args) == 0
    doc = json.loads((build / "result.json").read_text())
    assert doc["status"] == "succeeded"
    assert doc["bitstream"] == "gateware/cloud_fpga_soc.bit"
    assert doc["identity"] == "flash-time"
    assert doc["clock_variants"] == {}
    assert doc["design_clock_hz"] is None
    assert doc["solve_cycle_counter"] is False
    assert doc["pnr_report"] is None


def test_pnr_report_is_named_relative_to_the_build_dir(tmp_path, monkeypatch):
    build, args = _args(tmp_path)
    bit = _bit(build)
    report = bit.parent / "nextpnr_report.json"
    report.write_text("{}")
    monkeypatch.setattr(
        cli,
        "run_pipeline",
        MagicMock(return_value=BuildResult(bitstream_path=bit, pnr_report=report)),
    )
    cli.main(args)
    doc = json.loads((build / "result.json").read_text())
    assert doc["pnr_report"] == "gateware/nextpnr_report.json"


def test_achieved_clock_and_counter_are_reported(tmp_path, monkeypatch):
    build, args = _args(tmp_path, "--solve-cycle-counter")
    monkeypatch.setattr(
        cli,
        "run_pipeline",
        MagicMock(
            return_value=BuildResult(
                bitstream_path=_bit(build),
                design_clock_hz=58_909_090.9,
                solve_cycle_counter=True,
            )
        ),
    )
    cli.main(args)
    doc = json.loads((build / "result.json").read_text())
    assert doc["design_clock_hz"] == 58_909_090.9
    assert doc["solve_cycle_counter"] is True


def test_knobs_reach_the_pipeline(tmp_path, monkeypatch):
    build, args = _args(
        tmp_path,
        "--fpga-id", "3", "--sys-clk-freq", "75000000", "--timing-target-mhz", "80",
        "--top", "top", "--gateware-timeout", "7200", "--nextpnr-seed", "5",
        "--nextpnr-placer", "sa",
    )  # fmt: skip
    pipeline = MagicMock(
        return_value=BuildResult(bitstream_path=_bit(build), logs={})
    )
    monkeypatch.setattr(cli, "run_pipeline", pipeline)
    cli.main(args)
    assert pipeline.call_args.args[2:] == (3, 75_000_000, 80.0, "top")
    kw = pipeline.call_args.kwargs
    assert (kw["gateware_timeout"], kw["nextpnr_seed"], kw["nextpnr_placer"]) == (
        7200,
        5,
        "sa",
    )
    assert kw["solve_cycle_counter"] is False


def test_solve_cycle_counter_flag_reaches_the_pipeline(tmp_path, monkeypatch):
    build, args = _args(tmp_path, "--solve-cycle-counter")
    pipeline = MagicMock(
        return_value=BuildResult(bitstream_path=_bit(build), logs={})
    )
    monkeypatch.setattr(cli, "run_pipeline", pipeline)
    cli.main(args)
    assert pipeline.call_args.kwargs["solve_cycle_counter"] is True


def test_variants_are_packed_when_asked_and_named_relatively(tmp_path, monkeypatch):
    build, args = _args(tmp_path, "--built-hz", "50000000")
    bit = _bit(build)
    monkeypatch.setattr(
        cli, "run_pipeline", MagicMock(return_value=BuildResult(bitstream_path=bit))
    )

    def fake(gateware_dir, out_dir, *, built_hz):
        assert (gateware_dir, built_hz) == (bit.parent, 50_000_000)
        out_dir.mkdir()
        path = out_dir / "60000000.bit"
        path.write_bytes(b"\xff")
        return [ClockVariant(hz=60_000_000, divider=10, bitstream_path=path)]

    monkeypatch.setattr(cli, "emit_clock_variants", fake)
    cli.main(args)
    doc = json.loads((build / "result.json").read_text())
    assert doc["clock_variants"] == {"60000000": "variants/60000000.bit"}
    assert "1 clock variants" in doc["clock_variants_note"]


def test_variant_trouble_costs_only_the_variants(tmp_path, monkeypatch):
    build, args = _args(tmp_path, "--built-hz", "50000000")
    monkeypatch.setattr(
        cli,
        "run_pipeline",
        MagicMock(return_value=BuildResult(bitstream_path=_bit(build))),
    )
    monkeypatch.setattr(
        cli, "emit_clock_variants", MagicMock(side_effect=ClockVariantError("odd PLL"))
    )
    cli.main(args)
    doc = json.loads((build / "result.json").read_text())
    assert doc["status"] == "succeeded"
    assert doc["clock_variants"] == {}
    assert "odd PLL" in doc["clock_variants_note"]
