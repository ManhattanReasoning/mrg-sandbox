"""Exporting designs that lean on block RAM (issue #36): large zeroed
memories must not blow up the export, and ECP5 primitives may be instantiated.
Needs amaranth, and yosys on PATH for the end-to-end cases.
"""

import shutil
import textwrap

import pytest

pytest.importorskip("amaranth")

from cloud_fpga_firmware.export import (  # noqa: E402
    _drop_large_zero_inits,
    export_user_design,
    export_verilog_design,
)

needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="yosys not installed"
)


def _rtlil(depth, init, writable=True):
    from amaranth import Module, Signal
    from amaranth.back.rtlil import convert
    from amaranth.lib.memory import Memory

    m = Module()
    m.submodules.mem = mem = Memory(shape=8, depth=depth, init=init)
    addr, data = Signal(range(depth)), Signal(8)
    read = mem.read_port()
    m.d.comb += [read.addr.eq(addr), data.eq(read.data)]
    ports = [addr, data]
    if writable:
        write = mem.write_port()
        value, enable = Signal(8), Signal()
        m.d.comb += [
            write.addr.eq(addr),
            write.data.eq(value),
            write.en.eq(enable),
        ]
        ports += [value, enable]
    return convert(m, ports=ports)


def test_a_large_zeroed_memory_loses_only_its_initialiser():
    before = _rtlil(2048, [])
    after = _drop_large_zero_inits(before)
    assert "$meminit_v2" in before and "$meminit_v2" not in after
    assert after.count("$memwr_v2") == before.count("$memwr_v2")
    assert after.count("$memrd_v2") == before.count("$memrd_v2")


@pytest.mark.parametrize(
    ("depth", "init", "writable"),
    [
        (2048, [0] * 2047 + [1], True),  # contents that matter
        (1024, [], True),  # small enough to export quickly as it is
        (2048, [], False),  # never written, so its zeros are its contents
    ],
)
def test_other_initialisers_are_kept(depth, init, writable):
    before = _rtlil(depth, init, writable)
    assert _drop_large_zero_inits(before) == before


_AMARANTH = """
    from amaranth import Elaboratable, Instance, Module, Signal, ClockSignal
    from amaranth.lib.memory import Memory

    class Top(Elaboratable):
        def __init__(self):
            self.wb_cyc = Signal()
            self.wb_stb = Signal()
            self.wb_we = Signal()
            self.wb_adr = Signal(9)
            self.wb_dat_w = Signal(32)
            self.wb_sel = Signal(4)
            self.wb_dat_r = Signal(32)
            self.wb_ack = Signal()

        def elaborate(self, platform):
            m = Module()
            m.submodules.mem = mem = Memory(shape=32, depth=65536, init=[])
            write, read = mem.write_port(), mem.read_port()
            low = Signal()
            m.submodules.ram = Instance(
                "DP16KD",
                p_DATA_WIDTH_A=18,
                i_CLKA=ClockSignal(),
                i_ADA4=self.wb_adr[0],
                o_DOB0=low,
            )
            m.d.comb += [
                write.addr.eq(self.wb_adr),
                write.data.eq(self.wb_dat_w),
                write.en.eq(self.wb_we),
                read.addr.eq(self.wb_adr),
                self.wb_dat_r.eq(read.data ^ low),
                self.wb_ack.eq(self.wb_stb),
            ]
            return m
"""


@needs_yosys
def test_amaranth_design_with_big_memory_and_dp16kd_exports(tmp_path):
    design = tmp_path / "design.py"
    design.write_text(textwrap.dedent(_AMARANTH))
    out = open(export_user_design(str(design), str(tmp_path / "out"))).read()
    assert "DP16KD" in out
    # 65536 words of initialiser would be as many lines (and minutes).
    assert len(out.splitlines()) < 2000


@needs_yosys
def test_verilog_design_may_instantiate_dp16kd(tmp_path):
    design = tmp_path / "design.v"
    design.write_text(
        textwrap.dedent("""
        module top(
            input clk, input rst, input wb_cyc, input wb_stb, input wb_we,
            input [8:0] wb_adr, input [31:0] wb_dat_w, input [3:0] wb_sel,
            output [31:0] wb_dat_r, output wb_ack
        );
            DP16KD ram (.CLKA(clk), .ADA4(wb_adr[0]), .DOB0(wb_dat_r[0]));
            assign wb_ack = wb_stb;
        endmodule
        """)
    )
    out = open(export_verilog_design(str(design), str(tmp_path / "out"))).read()
    assert "DP16KD" in out


@needs_yosys
def test_an_unknown_module_is_still_rejected(tmp_path):
    import subprocess

    design = tmp_path / "design.v"
    design.write_text(
        textwrap.dedent("""
        module top(
            input clk, input rst, input wb_cyc, input wb_stb, input wb_we,
            input [8:0] wb_adr, input [31:0] wb_dat_w, input [3:0] wb_sel,
            output [31:0] wb_dat_r, output wb_ack
        );
            DP16KX ram (.CLKA(clk));
        endmodule
        """)
    )
    with pytest.raises(subprocess.CalledProcessError):
        export_verilog_design(str(design), str(tmp_path / "out"))
