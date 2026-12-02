"""User GPIO: the pin map, the port contract, and its path through export.

The contract checks (gpio_spec) need nothing; the export round trips need
yosys (and amaranth for the Amaranth one) and self-skip without them. The
SoC wiring test needs LiteX and self-skips without it.
"""

import shutil
import textwrap

import pytest

from cloud_fpga_firmware.gpio import (
    DEFAULT_PULL,
    GPIO_PINS,
    NO_GPIO,
    GpioContractError,
    gpio_spec,
    read_gpio_spec,
)

needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="yosys not installed"
)

N = len(GPIO_PINS)
IN, OUT = "input", "output"
PULL = "mrg_gpio_pull"

# Balls the SoC itself drives or reads (platform.py _io): clock, RMII PHY,
# LEDs. No user GPIO pin may ever be one of them.
SOC_BALLS = {
    "A10",
    "J4", "K2", "M5", "J5", "G1", "N5", "L5", "L4", "K4",
    "A13", "A12", "B19", "A18", "B18", "C17", "A17", "B17",
}  # fmt: skip


# Never user outputs (Lattice FPGA-EB-02017-1.3): DIP switch SW5, push
# buttons (GSRN, PROGRAMN, BUTTON_1), config-mode switch SW1, the eight user
# LEDs and three status LEDs, clock inputs, the J40 balls (Ethernet PHY and
# the rest of that header).
DO_NOT_DRIVE = {
    "J1", "H1", "K1", "E15", "D16", "B16", "C16", "A16",
    "G2", "W3", "P4",
    "U4", "T4", "R4",
    "A13", "A12", "B19", "A18", "B18", "C17", "A17", "B17", "P3", "V3", "Y3",
    "A10", "B11", "C11", "Y19", "W20",
    "K2", "A15", "F1", "H2", "G1", "J4", "J5", "J3", "K3", "L4", "L5", "M4",
    "N5", "N4", "P5", "N3", "M3", "K5", "M5", "L3", "N2", "M1", "L2", "L1",
    "N1", "C14", "P1", "E14", "D14", "K4",
}  # fmt: skip

# J39 balls by bank (Trellis iodb for LFE5UM5G-85F, CABGA381).
BANK0 = {"A9", "B10", "E7", "A11"}
BANK1 = {
    "D15", "B15", "C15", "B13", "B20", "D11", "E11", "B12", "C12", "D12",
    "E12", "C13", "D13", "E13", "A14", "A19",
}  # fmt: skip


class TestPinMap:
    def test_twenty_j39_pins(self):
        assert len(GPIO_PINS) == 20
        assert all(p.header.startswith("J39 pin ") for p in GPIO_PINS)
        assert {p.ball for p in GPIO_PINS} == BANK0 | BANK1

    def test_iostandard_follows_bank(self):
        for p in GPIO_PINS:
            want = "LVCMOS33" if p.ball in BANK0 else "LVCMOS25"
            assert p.iostandard == want, p

    def test_no_do_not_drive_ball(self):
        assert not {p.ball for p in GPIO_PINS} & DO_NOT_DRIVE

    def test_balls_unique(self):
        balls = [p.ball for p in GPIO_PINS]
        assert len(set(balls)) == len(balls)

    def test_no_soc_ball(self):
        assert not {p.ball for p in GPIO_PINS} & SOC_BALLS

    def test_no_ball_in_platform_io(self):
        pytest.importorskip("litex")
        from cloud_fpga_firmware.platform import _io

        used = set()
        for res in _io:
            for item in res[2:]:
                for c in getattr(item, "constraints", [item]):
                    used.update(getattr(c, "identifiers", []))
        assert used, "platform _io parsed to no balls"
        assert not {p.ball for p in GPIO_PINS} & used


class TestGpioSpec:
    def test_no_ports_is_no_gpio(self):
        assert gpio_spec({}) == NO_GPIO
        assert NO_GPIO.width == 0 and NO_GPIO.pins == ()

    def test_full_bidirectional(self):
        spec = gpio_spec(
            {"gpio_i": (N, "input"), "gpio_o": (N, "output"), "gpio_oe": (N, "output")}
        )
        assert spec.width == N and spec.has_input and spec.has_output
        assert spec.pull == (DEFAULT_PULL,) * N
        assert spec.pins == GPIO_PINS

    def test_input_only_narrow(self):
        spec = gpio_spec({"gpio_i": (2, "input")})
        assert (spec.width, spec.has_input, spec.has_output) == (2, True, False)
        assert spec.pins == GPIO_PINS[:2]

    def test_output_only(self):
        spec = gpio_spec({"gpio_o": (3, "output"), "gpio_oe": (3, "output")})
        assert (spec.has_input, spec.has_output) == (False, True)

    @pytest.mark.parametrize(
        "ports, match",
        [
            ({"gpio_o": (4, "output")}, "go together"),
            ({"gpio_oe": (4, "output")}, "go together"),
            ({"gpio_i": (4, "output")}, "must be an input"),
            ({"gpio_o": (4, "output"), "gpio_oe": (4, "input")}, "never drives"),
            ({"gpio_i": (4, IN), "gpio_o": (3, OUT), "gpio_oe": (3, OUT)}, "width"),
            ({"gpio_i": (N + 1, "input")}, "out of range"),
            ({"gpio_x": (1, "input")}, "unknown GPIO port"),
        ],
    )  # fmt: skip
    def test_bad_ports(self, ports, match):
        with pytest.raises(GpioContractError, match=match):
            gpio_spec(ports)

    def test_pull_one_value_for_all(self):
        spec = gpio_spec({"gpio_i": (3, "input")}, {"gpio_i": {"mrg_gpio_pull": "up"}})
        assert spec.pull == ("UP", "UP", "UP")

    def test_pull_per_pin(self):
        spec = gpio_spec(
            {"gpio_i": (3, "input")}, {"gpio_i": {"mrg_gpio_pull": "UP NONE DOWN"}}
        )
        assert spec.pull == ("UP", "NONE", "DOWN")

    def test_pull_on_output_port(self):
        spec = gpio_spec(
            {"gpio_o": (2, "output"), "gpio_oe": (2, "output")},
            {"gpio_oe": {"mrg_gpio_pull": "NONE"}},
        )
        assert spec.pull == ("NONE", "NONE")

    @pytest.mark.parametrize("value", ["SIDEWAYS", "UP UP", 1])
    def test_bad_pull(self, value):
        with pytest.raises(GpioContractError, match="mrg_gpio_pull"):
            gpio_spec({"gpio_i": (3, "input")}, {"gpio_i": {"mrg_gpio_pull": value}})

    def test_conflicting_pulls(self):
        with pytest.raises(GpioContractError, match="conflicting"):
            gpio_spec(
                {"gpio_i": (1, IN), "gpio_oe": (1, OUT), "gpio_o": (1, OUT)},
                {"gpio_i": {PULL: "UP"}, "gpio_oe": {PULL: "NONE"}},
            )  # fmt: skip


_WB = """
    input  wire clk, input wire rst,
    input  wire wb_cyc, input wire wb_stb, input wire wb_we,
    input  wire [8:0] wb_adr, input wire [31:0] wb_dat_w,
    input  wire [3:0] wb_sel,
    output reg [31:0] wb_dat_r, output reg wb_ack"""


def _verilog(tmp_path, gpio_ports, body=""):
    path = tmp_path / "design.v"
    path.write_text(
        textwrap.dedent(
            f"""
            module top({_WB}{gpio_ports});
                always @(posedge clk) begin
                    wb_ack <= wb_cyc && wb_stb;
                    wb_dat_r <= 32'b0;
                end
            {body}
            endmodule
            """
        )
    )
    return path


@needs_yosys
class TestVerilogExport:
    def test_wishbone_only_still_works(self, tmp_path):
        from cloud_fpga_firmware.export import export_verilog_design

        out = export_verilog_design(str(_verilog(tmp_path, "")), str(tmp_path / "o"))
        assert read_gpio_spec(out) == NO_GPIO

    def test_gpio_ports_and_pull_reach_user_design(self, tmp_path):
        from cloud_fpga_firmware.export import export_verilog_design

        path = _verilog(
            tmp_path,
            ',\n    (* mrg_gpio_pull = "UP" *) input wire [3:0] gpio_i,'
            "\n    output wire [3:0] gpio_o, output wire [3:0] gpio_oe",
            "    assign gpio_o = gpio_i; assign gpio_oe = 4'b0011;",
        )
        out = export_verilog_design(str(path), str(tmp_path / "o"))
        spec = read_gpio_spec(out)
        assert spec.width == 4 and spec.has_input and spec.has_output
        assert spec.pull == ("UP",) * 4

    def test_malformed_gpio_is_rejected(self, tmp_path):
        from cloud_fpga_firmware.export import resolve_verilog_top

        path = _verilog(
            tmp_path, ",\n    output wire [3:0] gpio_o", "assign gpio_o = 0;"
        )
        with pytest.raises(SystemExit, match="go together"):
            resolve_verilog_top(str(path))

    def test_bad_pull_is_rejected_at_export(self, tmp_path):
        from cloud_fpga_firmware.export import export_verilog_design

        path = _verilog(
            tmp_path, ',\n    (* mrg_gpio_pull = "SIDEWAYS" *) input wire [3:0] gpio_i'
        )
        with pytest.raises(SystemExit, match="mrg_gpio_pull"):
            export_verilog_design(str(path), str(tmp_path / "o"))

    def test_other_extra_port_still_rejected(self, tmp_path):
        from cloud_fpga_firmware.export import resolve_verilog_top

        path = _verilog(tmp_path, ",\n    output wire led", "assign led = 0;")
        with pytest.raises(SystemExit, match="got none"):
            resolve_verilog_top(str(path))


_AMARANTH = """
from amaranth.hdl import Elaboratable, Module, Signal

class Design(Elaboratable):
    def __init__(self):
        self.wb_cyc = Signal()
        self.wb_stb = Signal()
        self.wb_we = Signal()
        self.wb_adr = Signal(9)
        self.wb_dat_w = Signal(32)
        self.wb_sel = Signal(4)
        self.wb_dat_r = Signal(32)
        self.wb_ack = Signal()
        self.gpio_i = Signal(2, attrs={{"mrg_gpio_pull": "UP DOWN"}})
        self.gpio_o = Signal(2)
        self.gpio_oe = Signal(2)

    def elaborate(self, platform):
        m = Module()
        m.d.sync += self.wb_ack.eq(self.wb_cyc & self.wb_stb & ~self.wb_ack)
        m.d.sync += self.wb_dat_r.eq(self.gpio_i)
        m.d.comb += self.gpio_o.eq(self.wb_dat_w[:2])
        {drive_oe}
        return m
"""


@needs_yosys
class TestAmaranthExport:
    def _export(self, tmp_path, drive_oe):
        pytest.importorskip("amaranth")
        from cloud_fpga_firmware.export import export_user_design

        path = tmp_path / "design.py"
        path.write_text(_AMARANTH.format(drive_oe=drive_oe))
        return export_user_design(str(path), str(tmp_path / "o"))

    def test_gpio_ports_and_pull(self, tmp_path):
        out = self._export(tmp_path, "m.d.comb += self.gpio_oe.eq(0b01)")
        spec = read_gpio_spec(out)
        assert (spec.width, spec.has_input, spec.has_output) == (2, True, True)
        assert spec.pull == ("UP", "DOWN")

    def test_undriven_oe_is_an_input_and_rejected(self, tmp_path):
        with pytest.raises(SystemExit, match="never drives"):
            self._export(tmp_path, "pass")


def test_soc_wires_pads():
    """CloudFPGASoC gives each requested GPIO pin a pad with its pull mode."""
    pytest.importorskip("litex")
    from cloud_fpga_firmware.gpio import GpioSpec
    from cloud_fpga_firmware.platform import ECP5EvalPlatform, gpio_io

    spec = GpioSpec(
        width=3, has_input=True, has_output=True, pull=("UP", "DOWN", "NONE")
    )
    io = gpio_io(spec)
    assert [r[1] for r in io] == [0, 1, 2]
    assert [r[2].identifiers for r in io] == [[p.ball] for p in GPIO_PINS[:3]]
    assert [r[4].misc for r in io] == ["PULLMODE=UP", "PULLMODE=DOWN", "PULLMODE=NONE"]

    platform = ECP5EvalPlatform()
    platform.add_extension(io)
    for n in range(3):
        platform.request("user_gpio", n)
    with pytest.raises(Exception):
        platform.request("user_gpio", 3)
