"""Real export checks: run inside mrg-sandbox with both source trees on PYTHONPATH."""

import importlib.util
import io
import json
import shutil
import zipfile

import pytest

from cloud_fpga_firmware.compiler.errors import DesignExportError
from cloud_fpga_firmware.compiler.stages import export_design

pytestmark = pytest.mark.skipif(
    shutil.which("yosys") is None
    or importlib.util.find_spec("cloud_fpga_firmware") is None,
    reason="requires the firmware/Yosys toolchain",
)

PYTHON_MAIN = """from amaranth import Elaboratable, Module, Signal
from helpers.constants import VALUE
class Slave(Elaboratable):
    def __init__(self):
        for name, width in [('wb_cyc', 1), ('wb_stb', 1), ('wb_we', 1),
                            ('wb_adr', 9), ('wb_dat_w', 32), ('wb_sel', 4),
                            ('wb_dat_r', 32), ('wb_ack', 1)]:
            setattr(self, name, Signal(width, name=name))
    def elaborate(self, platform):
        m = Module()
        m.d.comb += self.wb_dat_r.eq(VALUE)
        m.d.sync += self.wb_ack.eq(self.wb_cyc & self.wb_stb & ~self.wb_ack)
        return m
"""

VERILOG_MAIN = """module example_top(input clk, rst, wb_cyc, wb_stb, wb_we,
    input [8:0] wb_adr, input [31:0] wb_dat_w, input [3:0] wb_sel,
    output [31:0] wb_dat_r, output wb_ack);
    child sub(.value(wb_dat_r));
    assign wb_ack = wb_cyc & wb_stb;
endmodule
"""


@pytest.mark.parametrize("language", ["python", "verilog"])
@pytest.mark.parametrize("missing", [False, True])
def test_zip_to_real_user_design(tmp_path, language, missing):
    if language == "python":
        entry = "design.py"
        files = {entry: PYTHON_MAIN}
        if not missing:
            files["helpers/constants.py"] = "VALUE = 0x12345678"
    else:
        entry = "design.v"
        files = {
            entry: VERILOG_MAIN,
            "rtl/child.v": '`include "values.vh"\nmodule child(output [31:0] value); '
            "assign value = `VALUE; endmodule",
        }
        if not missing:
            files["include/values.vh"] = "`define VALUE 32'h12345678\n"
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "mrg-project.json", json.dumps({"version": 1, "entrypoint": entry})
        )
        for name, content in files.items():
            archive.writestr(name, content)
    path = tmp_path / "project.zip"
    path.write_bytes(data.getvalue())
    if missing:
        with pytest.raises(DesignExportError):
            export_design(path, tmp_path / "build")
    else:
        output = export_design(path, tmp_path / "build")
        assert "module user_design" in output.read_text()


@pytest.mark.parametrize("language", ["python", "verilog"])
def test_nested_entry_and_textual_verilog_include(tmp_path, language):
    if language == "python":
        entry = "designs/design.py"
        files = {entry: PYTHON_MAIN, "helpers/constants.py": "VALUE = 42"}
    else:
        entry = "rtl/design.v"
        files = {
            entry: '`include "child.v"\n' + VERILOG_MAIN,
            "include/child.v": (
                "module child(output [31:0] value); assign value = 42; endmodule"
            ),
        }
    path = tmp_path / "project.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "mrg-project.json",
            json.dumps(
                {
                    "version": 1,
                    "entrypoint": entry,
                    "verilog_sources": [],
                }
            ),
        )
        for name, content in files.items():
            archive.writestr(name, content)
    assert "module user_design" in export_design(path, tmp_path / "build").read_text()
