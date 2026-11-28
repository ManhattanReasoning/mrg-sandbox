"""Real-toolchain coverage for export_design() against a plain-Verilog design.

This drives the actual export_design() stage -- FIRMWARE_PYTHON + yosys --
against a real .v fixture. No LiteX/riscv-gcc (only export_design is
exercised; the other three
pipeline stages need the full firmware toolchain and aren't covered here).

Requires cloud_fpga_firmware importable under FIRMWARE_PYTHON and yosys on
PATH; skips cleanly otherwise. Set FIRMWARE_PYTHON to an interpreter with
cloud_fpga_firmware installed if it differs from the one running pytest.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cloud_fpga_firmware.compiler.errors import DesignExportError
from cloud_fpga_firmware.compiler.stages import export_design

_VERILOG_DESIGN = Path(__file__).resolve().parent / "fixtures" / "verilog_hello.v"


def _missing() -> str | None:
    # compiler/sandbox.py's run_sandboxed() sets an RLIMIT_AS ceiling via
    # preexec_fn -- reliable on Linux (what the builds run on),
    # but macOS's virtual-address-space accounting makes it fail the
    # subprocess outright rather than actually limiting memory. Skip on
    # anything but Linux instead of a confusing subprocess crash unrelated
    # to whatever a non-Linux contributor is actually working on.
    if sys.platform != "linux":
        return f"run_sandboxed's RLIMIT_AS needs Linux, not {sys.platform!r}"
    if shutil.which("yosys") is None:
        return "yosys not installed"
    firmware_python = os.environ.get("FIRMWARE_PYTHON", sys.executable)
    check = subprocess.run(
        [firmware_python, "-c", "import cloud_fpga_firmware"], capture_output=True
    )
    if check.returncode != 0:
        return "cloud_fpga_firmware not importable under FIRMWARE_PYTHON"
    if not _VERILOG_DESIGN.exists():
        return "fixtures/verilog_hello.v missing"
    return None


pytestmark = pytest.mark.skipif(bool(_missing()), reason=_missing() or "")


def test_export_design_dispatches_verilog_by_extension(tmp_path):
    """A .v design_path skips Amaranth entirely and still yields user_design.v."""
    verilog = export_design(_VERILOG_DESIGN, tmp_path)
    assert verilog.exists()
    assert "module user_design" in verilog.read_text()


def test_export_design_verilog_with_explicit_top(tmp_path):
    """top= reaches the export CLI for a Verilog design (ignored for Amaranth)."""
    verilog = export_design(_VERILOG_DESIGN, tmp_path, top="echo_slave")
    assert verilog.exists()
    assert "module user_design" in verilog.read_text()


def test_export_design_verilog_bad_top_raises(tmp_path):
    """An unresolvable top surfaces as the same DesignExportError as any
    other export failure, carrying the real yosys/exporter error in .log."""
    with pytest.raises(DesignExportError) as exc_info:
        export_design(_VERILOG_DESIGN, tmp_path, top="does_not_exist")
    assert "does_not_exist" in exc_info.value.log
