"""Formal proof (SymbiYosys) that the SPI flash reader can never write.

tests/formal/reader_safety.sv lists the properties; they are proved for all
input sequences (unbounded: IC3/PDR), not just simulated. A second run
checks the proof is not vacuous: the same harness must fail on a reader
whose READ command byte is mutated to page program (0x02), and on one that
enters quad mode without checking QE.

Needs migen and sby (with yosys-abc); self-skips without them.
"""

import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("migen")
pytestmark = pytest.mark.skipif(
    shutil.which("sby") is None or shutil.which("yosys-abc") is None,
    reason="SymbiYosys not installed",
)

sys.path.insert(0, str(Path(__file__).parent))
from flash_rtl import core_top_verilog  # noqa: E402

HARNESS = Path(__file__).resolve().parents[1] / "formal" / "reader_safety.sv"

SBY = """
[options]
mode {mode}
{depth}

[engines]
{engine}

[script]
read_verilog core_top.v
read_verilog -formal reader_safety.sv
prep -top reader_safety

[files]
core_top.v
{harness}
"""


def _sby(tmp_path, name, verilog, mode, engine, depth=""):
    d = tmp_path / name
    d.mkdir()
    (d / "core_top.v").write_text(verilog)
    (d / f"{name}.sby").write_text(
        textwrap.dedent(
            SBY.format(mode=mode, engine=engine, depth=depth, harness=HARNESS)
        )
    )
    proc = subprocess.run(
        ["sby", "-f", f"{name}.sby"], cwd=d, capture_output=True, text=True,
        timeout=1800,
    )  # fmt: skip
    return proc.returncode, proc.stdout


def test_reader_can_never_write(tmp_path):
    rc, out = _sby(tmp_path, "prove", core_top_verilog(), "prove", "abc pdr")
    assert rc == 0 and "DONE (PASS" in out, out[-4000:]


@pytest.mark.parametrize(
    "name, value",
    [
        ("CMD_READ", 0x02),  # page program instead of READ
        ("SR_QE", 0x00),  # quad mode without QE: releases IO2/IO3
    ],
)
def test_the_proof_catches_a_broken_reader(tmp_path, monkeypatch, name, value):
    from cloud_fpga_firmware import flashreader

    monkeypatch.setattr(flashreader, name, value)
    rc, out = _sby(
        tmp_path, "mutant", core_top_verilog(startup_cycles=4), "bmc",
        "smtbmc boolector", depth="depth 100",
    )  # fmt: skip
    assert rc != 0 and "DONE (FAIL" in out, out[-4000:]
