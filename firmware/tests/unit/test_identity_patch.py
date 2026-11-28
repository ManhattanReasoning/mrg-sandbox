"""Toolchain tests for the flash-time identity patch.

Builds tiny ECP5 bitstreams whose BRAM holds the identity placeholder (yosys
-> nextpnr-ecp5 -> ecppack, a few seconds) and runs patch_bitstream on them:
patch + verify succeeds, a patched bitstream is refused, a bitstream without
the placeholder is refused, and two placeholder BRAMs are refused. Skipped
when the Trellis/yosys tools are not installed.
"""

import shutil
import subprocess

import pytest

from cloud_fpga_firmware import identity as ident

TOOLS = ("yosys", "nextpnr-ecp5", "ecppack", "ecpunpack", "ecpbram")
pytestmark = pytest.mark.skipif(
    any(shutil.which(t) is None for t in TOOLS),
    reason="ECP5 toolchain (yosys, nextpnr-ecp5, prjtrellis) not installed",
)


def _build(tmp, name, init_files):
    """A bitstream with one 512x32 ROM per hex file in ``init_files``."""
    mems = "\n".join(
        f"  reg [31:0] m{i} [0:511];\n"
        f'  initial $readmemh("{path}", m{i});\n'
        f"  always @(posedge clk) q{i} <= m{i}[a];"
        for i, path in enumerate(init_files)
    )
    ports = ", ".join(f"output reg [31:0] q{i}" for i in range(len(init_files)))
    v = tmp / f"{name}.v"
    v.write_text(f"module top(input clk, input [8:0] a, {ports});\n{mems}\nendmodule\n")
    js, cfg, bit = tmp / f"{name}.json", tmp / f"{name}.config", tmp / f"{name}.bit"
    subprocess.run(["yosys", "-q", "-p",
                    f"read_verilog {v}; synth_ecp5 -top top -json {js}"], check=True)
    subprocess.run(["nextpnr-ecp5", "-q", "--25k", "--package", "CABGA381",
                    "--json", str(js), "--textcfg", str(cfg),
                    "--lpf-allow-unconstrained"], check=True, capture_output=True)
    subprocess.run(["ecppack", *ident.ECPPACK_FLAGS, str(cfg), str(bit)], check=True)
    return bit


@pytest.fixture(scope="module")
def bits(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("identity_bits")
    other = tmp / "other.hex"
    # Any content that is not the placeholder (here: the board-0 image).
    other.write_text(ident.format_hex(ident.identity_words(0)))
    ph = ident.PLACEHOLDER_PATH
    return {
        "one": _build(tmp, "one", [ph]),
        "none": _build(tmp, "none", [other]),
        "two": _build(tmp, "two", [ph, ph]),
    }


def _contains(bit, tmp, words):
    """Does the bitstream contain a BRAM holding ``words``? (ecpbram probe)"""
    src, cfg, out = tmp / "probe_src.hex", tmp / "probe.config", tmp / "probe.out"
    dst = tmp / "probe_dst.hex"
    src.write_text(ident.format_hex(words))
    dst.write_text(ident.format_hex([~w & 0xFFFFFFFF for w in words]))
    subprocess.run(["ecpunpack", str(bit), str(cfg)], check=True, capture_output=True)
    subprocess.run(["ecpbram", "-i", str(cfg), "-o", str(out),
                    "-f", str(src), "-t", str(dst)], check=True, capture_output=True)
    return cfg.read_text() != out.read_text()


def test_patch_and_verify(bits, tmp_path):
    out = tmp_path / "board3.bit"
    res = ident.patch_bitstream(bits["one"], 3, out)
    assert res.board == ident.board_network(3)
    assert 0 < res.changed_lines <= ident.BRAM_INIT_LINES
    placeholder = ident.load_placeholder()
    assert _contains(out, tmp_path, ident.identity_words(3, placeholder))
    assert not _contains(out, tmp_path, placeholder)
    assert _contains(bits["one"], tmp_path, placeholder)  # input untouched


def test_patched_bitstream_is_refused(bits, tmp_path):
    once = tmp_path / "once.bit"
    ident.patch_bitstream(bits["one"], 1, once)
    with pytest.raises(ident.IdentityPatchError, match="not found"):
        ident.patch_bitstream(once, 2, tmp_path / "twice.bit")
    assert not (tmp_path / "twice.bit").exists()


def test_missing_placeholder_is_refused(bits, tmp_path):
    with pytest.raises(ident.IdentityPatchError, match="not found"):
        ident.patch_bitstream(bits["none"], 0, tmp_path / "x.bit")
    assert not (tmp_path / "x.bit").exists()


def test_ambiguous_placeholder_is_refused(bits, tmp_path):
    with pytest.raises(ident.IdentityPatchError, match="exactly one BRAM"):
        ident.patch_bitstream(bits["two"], 0, tmp_path / "x.bit")
    assert not (tmp_path / "x.bit").exists()


def test_cli_patch_exit_codes(bits, tmp_path, capsys):
    out = tmp_path / "cli.bit"
    assert ident.main(["patch", str(bits["one"]), "4", "-o", str(out)]) == 0
    assert "192.168.1.105" in capsys.readouterr().out
    assert ident.main(["patch", str(out), "4", "-o", str(tmp_path / "y.bit")]) == 2
    assert "REFUSE" in capsys.readouterr().err


def test_missing_tool_reported(bits, tmp_path):
    with pytest.raises(FileNotFoundError, match="ecpunpack"):
        ident.patch_bitstream(bits["one"], 0, tmp_path / "x.bit", tool_dir=tmp_path)


def test_patch_in_place_is_refused(bits, tmp_path):
    # Overwriting the pristine upload would make it impossible to re-patch.
    src = tmp_path / "in.bit"
    shutil.copyfile(bits["one"], src)
    with pytest.raises(ValueError, match="differ"):
        ident.patch_bitstream(src, 0, src)
    assert src.read_bytes() == bits["one"].read_bytes()
