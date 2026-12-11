"""flashcheck: telling from a bitstream whether the fabric can clock the flash.

The parser test needs nothing. The bitstream round trip builds two tiny
designs for the board's device (one with USRMCLK, one without) and needs
yosys, nextpnr-ecp5, ecppack and ecpunpack; it self-skips without them.
"""

import shutil
import subprocess

import pytest

from cloud_fpga_firmware.flashcheck import (
    bitstream_drives_flash_clock,
    config_drives_flash_clock,
    main,
)


def test_parser():
    assert config_drives_flash_clock(
        ".tile MIB_R95C7:EFB3_PICB1\nenum: CCLK.MODE USRMCLK\n\n.tile X\n"
    )
    assert not config_drives_flash_clock(".tile MIB_R95C7:EFB3_PICB1\n\n")
    assert not config_drives_flash_clock("")


_TOOLS = ("yosys", "nextpnr-ecp5", "ecppack", "ecpunpack")

_DESIGN = """
module top(input clk12, output led);
    reg [23:0] c;
    always @(posedge clk12) c <= c + 1;
    assign led = c[23];
    {extra}
endmodule
"""


def _bitstream(tmp_path, name, extra):
    src = tmp_path / f"{name}.v"
    src.write_text(_DESIGN.format(extra=extra))
    lpf = tmp_path / "top.lpf"
    lpf.write_text(
        'LOCATE COMP "clk12" SITE "A10"; IOBUF PORT "clk12" IO_TYPE=LVCMOS33;\n'
        'LOCATE COMP "led" SITE "A13"; IOBUF PORT "led" IO_TYPE=LVCMOS25;\n'
    )
    js, cfg, bit = (tmp_path / f"{name}{ext}" for ext in (".json", ".config", ".bit"))
    run = lambda *cmd: subprocess.run(cmd, check=True, capture_output=True)  # noqa: E731
    run("yosys", "-q", "-p", f"synth_ecp5 -top top -json {js}", str(src))
    run(
        "nextpnr-ecp5", "--um5g-85k", "--package", "CABGA381", "--json", str(js),
        "--lpf", str(lpf), "--textcfg", str(cfg), "--quiet",
    )  # fmt: skip
    run("ecppack", str(cfg), str(bit))
    return bit


@pytest.mark.skipif(
    any(shutil.which(t) is None for t in _TOOLS), reason="ECP5 toolchain not installed"
)
def test_bitstreams(tmp_path, capsys):
    plain = _bitstream(tmp_path, "plain", "")
    mclk = _bitstream(
        tmp_path, "mclk", "USRMCLK u (.USRMCLKI(c[3]), .USRMCLKTS(1'b0));"
    )
    assert not bitstream_drives_flash_clock(plain)
    assert bitstream_drives_flash_clock(mclk)
    assert main([str(plain)]) == 0
    assert main([str(plain), str(mclk)]) == 1
    assert "DRIVES" in capsys.readouterr().out
