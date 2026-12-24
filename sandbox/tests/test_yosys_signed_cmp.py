"""Regression test: synth_ecp5 must map narrow signed comparisons correctly (#51).

Yosys 0.66's cmp2lut.v read a negative constant in a narrow signed comparison
as a large positive one, so ``$signed(x) < -3'sd3`` on a 3-bit ``x`` was mapped
to a constant 1, with no warning. Upstream fixed it in Yosys 0.69 (commit
bd90d0e, "cmp2lut techmap fix").

The check does not trust Yosys to judge its own output: the mapped netlist
(LUT4/CCU2C/... after synth_ecp5) is read from ``write_json`` and evaluated
here, for every input, against truth tables computed in Python.
"""

from __future__ import annotations

import json
import operator
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mrg_build import toolchain  # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("yosys", path=toolchain._env()["PATH"]) is None,
    reason="oss-cad-suite not installed",
)

_OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def _synth(src: str, tmp_path: Path) -> dict:
    """synth_ecp5 ``src`` (top module ``top``); return the mapped module's JSON."""
    (tmp_path / "in.v").write_text(src)
    proc = subprocess.run(
        ["yosys", "-q", "-p", "read_verilog in.v; synth_ecp5 -top top -json out.json"],
        cwd=tmp_path,
        env=toolchain._env(),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads((tmp_path / "out.json").read_text())["modules"]["top"]


def _lut(init: int, *ins: int) -> int:
    return (init >> sum(b << i for i, b in enumerate(ins))) & 1


def _evaluate(
    mod: dict, inputs: dict[str, int], outputs: dict[str, list]
) -> dict[str, int]:
    """Evaluate the combinational cells of an ECP5 netlist.

    The cell models follow yosys's own ecp5 simulation models (common_sim.vh,
    ccu2c_sim.vh). Registers are not modelled: ``outputs`` names the nets to
    read (a port's bits, or a register's D input).
    """
    drivers = {}
    for cell in mod["cells"].values():
        if cell["type"] == "TRELLIS_FF":
            continue
        for pin, direction in cell["port_directions"].items():
            if direction == "output":
                for b in cell["connections"][pin]:
                    drivers[b] = (cell, pin)
    values = {}
    for name, val in inputs.items():
        for i, b in enumerate(mod["ports"][name]["bits"]):
            values[b] = (val >> i) & 1

    def bit(b) -> int:
        if b in ("0", "1"):
            return int(b)
        if b not in values:
            cell, pin = drivers[b]  # KeyError: an undriven net
            values[b] = cell_out(cell, pin)
        return values[b]

    def cell_out(c: dict, pin: str) -> int:
        p = {k: bit(v[0]) for k, v in c["connections"].items()
             if c["port_directions"][k] == "input"}
        par, t = c["parameters"], c["type"]
        if t == "LUT4":
            return _lut(int(par["INIT"], 2), p["A"], p["B"], p["C"], p["D"])
        if t == "PFUMX":
            return p["ALUT"] if p["C0"] else p["BLUT"]
        if t == "L6MUX21":
            return p["D1"] if p["SD"] else p["D0"]
        if t == "CCU2C":
            cin, outs = p["CIN"], {}
            for h in (0, 1):
                init = int(par[f"INIT{h}"], 2)
                a, b_, c_, d = (p[f"{n}{h}"] for n in "ABCD")
                l4, l2 = _lut(init, a, b_, c_, d), _lut(init & 0xF, a, b_)
                inject = par[f"INJECT1_{h}"].strip() == "YES"
                outs[f"S{h}"] = l4 ^ (0 if inject else cin)
                cin = ((1 - l4) & (0 if inject else l2)) | (l4 & cin)
            outs["COUT"] = cin
            return outs[pin]
        raise AssertionError(f"no model for mapped cell type {t}")

    return {
        name: sum(bit(b) << i for i, b in enumerate(bits))
        for name, bits in outputs.items()
    }


def _signed(v: int, width: int) -> int:
    return v - (1 << width) if v >> (width - 1) else v


def _const(c: int, width: int) -> str:
    return f"-{width}'sd{-c}" if c < 0 else f"{width}'sd{c}"


@pytest.mark.parametrize("width", [2, 3, 4, 5, 6])
def test_signed_compare_matches_truth_table(tmp_path, width):
    lo, hi = -(1 << (width - 1)), (1 << (width - 1)) - 1
    # Every constant the width can hold: the bug was in the negative ones, the
    # rest guard against a fix that breaks the non-negative path.
    cases = [(op, c) for op in _OPS for c in range(lo, hi + 1)]
    src = [f"module top(input [{width - 1}:0] x, output [{len(cases) - 1}:0] y);"]
    src += [f"  assign y[{i}] = $signed(x) {op} {_const(c, width)};"
            for i, (op, c) in enumerate(cases)]
    mod = _synth("\n".join(src + ["endmodule\n"]), tmp_path)

    wrong = set()
    for v in range(1 << width):
        y = _evaluate(mod, {"x": v}, {"y": mod["ports"]["y"]["bits"]})["y"]
        for i, (op, c) in enumerate(cases):
            if (y >> i) & 1 != _OPS[op](_signed(v, width), c):
                wrong.add(f"x {op} {c}")
    assert not wrong, f"{width}-bit signed: mapped netlist wrong for {sorted(wrong)}"


def test_issue_51_repro_is_not_constant(tmp_path):
    """The exact module from #51: 0.66 mapped y to a constant 1."""
    mod = _synth(
        "module top(input clk, input [2:0] x, output reg y);\n"
        "  always @(posedge clk) y <= $signed(x) < -3'sd3;\n"
        "endmodule\n",
        tmp_path,
    )
    ffs = [c for c in mod["cells"].values() if c["type"] == "TRELLIS_FF"]
    assert len(ffs) == 1, "y must be a register, not a constant"
    # x < -3 holds only for x == -4 (3'b100): check the register's D input.
    d = ffs[0]["connections"]["DI"]
    got = [_evaluate(mod, {"x": v}, {"d": d})["d"] for v in range(8)]
    assert got == [int(v == 4) for v in range(8)], got
